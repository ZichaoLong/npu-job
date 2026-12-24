"""Shared-device scheduling policy. Time is in seconds, masks use host device IDs."""
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import math

from settings import SITE

DEVICE_COUNT = SITE["devices"]
ALL = (1 << DEVICE_COUNT) - 1
HALF_LIFE_HOURS = 12
USAGE_BONUS, USAGE_SCALE, CARD_SCALE = 6, 16, 8
MAX_DEFERRALS, MAX_USER_DEFERRALS = 3, 2
DEFERRAL_WINDOW, TERMINAL_TARGET = 86400, 600
INTERACTIVE_SECONDS = 3600
# Includes the local driver release check and the Slurm epilog interval.
RELEASE_ALLOWANCE = 90
START_REVIEW_SECONDS = 30
QOS = {"standard": (3, "preempt"), "priority": (2, "preempt"),
       "primary-wait": (1, "wait"), "primary-preempt": (1, "preempt")}


def qos_name(tier, mode):
    if tier == 1:
        return "primary-wait" if mode == "wait" else "primary-preempt"
    return "priority" if tier == 2 else "standard"

MAX_JOBS, MAX_RUNNING, MAX_AGING, GRACE_SECONDS = 32, 8, 4, 120
DECAY = math.log(2) / (HALF_LIFE_HOURS * 3600)
GUARANTEE = ((0, 43200, 21600, 14400, 10800, 7200, 7200, 3600, 3600)
             + (2400,) * max(0, DEVICE_COUNT - 8))[:DEVICE_COUNT + 1]
OCCUPIED = {"starting", "running", "saving", "ending"}

def interactive_limit(tier):
    return None if tier == 1 else INTERACTIVE_SECONDS


def public_rules():
    return dict(guarantees=list(GUARANTEE[1:DEVICE_COUNT+1]),default_tier=3,half_life=HALF_LIFE_HOURS,
                formula=f"S = W + {USAGE_BONUS}/(1+U/{USAGE_SCALE}) − C/{CARD_SCALE}",
                interactive_limit=1,interactive_seconds=INTERACTIVE_SECONDS,terminal_target=TERMINAL_TARGET,
                interactive_seconds_by_qos={q:interactive_limit(t) for q,(t,_) in QOS.items()},
                release_allowance=RELEASE_ALLOWANCE,start_review_seconds=START_REVIEW_SECONDS,
                deferrals=MAX_DEFERRALS,user_deferrals=MAX_USER_DEFERRALS,deferral_window=DEFERRAL_WINDOW,unfinished=MAX_JOBS,running=MAX_RUNNING,
                aging=MAX_AGING,guarantees_per_user=1,grace=GRACE_SECONDS)


def ids(mask):
    return [i for i in range(DEVICE_COUNT) if mask & (1 << i)]


def count(mask):
    return bin(mask).count("1")


def take(mask, n):
    result = 0
    for _ in range(n):
        bit = mask & -mask
        result |= bit
        mask ^= bit
    return result


@dataclass
class Job:
    key: str
    uid: int
    tier: int
    n: int
    entered: float
    fixed: int = 0
    mode: str = "preempt"
    interactive: bool = False
    backfill: bool = True
    hard: float = -1
    state: str = "pending"
    eligible: bool = True
    mask: int = 0
    age: float = 0
    held: float = 0
    remaining: float = 0
    borrowed: float = 0
    cuts: int = 0
    award: float = -1
    since: float = -1
    loan: bool = False
    reason: str = ""
    deadline: float = -1
    restarts: int = 0
    native: int = 0
    wait_reason: str = ""
    previous: int = 0
    submitted: float = -1
    intent: int = 0
    user_hold: bool = False
    notified: bool = False
    not_before: float = 0
    array_limit: int = 0
    awaiting_generation: int = -1
    held_at_dispatch: float = 0
    reserved_mask: int = 0
    reserved_since: float = -1
    window: float = -1
    loan_windows: list = field(default_factory=list)
    notice_at: float = -1
    return_reason: str = ""
    withdrawn_until: float = -1
    withdrawn_at: float = -1
    native_ready: bool = True
    deferrals: list = field(default_factory=list)
    pending_deferrals: list = field(default_factory=list)
    preference_reason: str = ""
    terminal_ready: float = -1
    attempt: int = 0
    start_reason: str = ""
    retry_at: float = -1
    retry_delay: float = 0
    fit_windows: list = field(default_factory=list)
    last_formal_start: float = -1
    notice_status: str = ""
    notice_retry_at: float = -1
    prefer_next: bool = False

    def __post_init__(self):
        if self.submitted < 0:
            self.submitted = self.entered
        if not (1 <= self.n <= DEVICE_COUNT and self.tier in (1, 2, 3)):
            raise ValueError("invalid device count or tier")
        if self.fixed and (self.fixed & ~ALL or count(self.fixed) != self.n):
            raise ValueError("invalid fixed devices")
        self.apply_interactive_limit()

    def apply_interactive_limit(self):
        limit = interactive_limit(self.tier)
        if self.interactive and limit is not None:
            self.hard = min(limit, self.hard) if self.hard >= 0 else limit

    def tie(self):
        return tuple(map(int, self.key.split("_")))

    def budget(self):
        return math.inf if self.hard < 0 else max(0, self.hard-self.held)

    def owns_round(self):
        return self.tier != 1 and self.award >= 0 and self.remaining > 0

    def round_committed(self):
        # A late release receipt can restore the unused balance of a saving job.
        return self.tier != 1 and (
            self.owns_round() or (self.state == "starting" and not self.loan)
            or (self.state in ("saving","ending") and self.award >= 0 and not self.loan)
            or bool(self.intent))

    def clear_window(self):
        self.reserved_mask, self.reserved_since, self.window = 0, -1, -1


class Policy:
    def __init__(self, now=0):
        self.now, self.jobs, self.usage = now, {}, {}
        self.offline = 0
        self.frozen = False
        self.waits = {}
        self.start_age_history = {}

    def dump(self):
        return dict(now=self.now, jobs=[asdict(j) for j in self.jobs.values()],
                    usage=self.usage, offline=self.offline, frozen=self.frozen,
                    start_age_history=self.start_age_history)

    @classmethod
    def load(cls, data):
        p = cls(data["now"])
        p.jobs = {j["key"]: Job(**j) for j in data["jobs"]}
        p.usage = {int(uid): u for uid, u in data["usage"].items()}
        p.offline, p.frozen = data.get("offline",0), data.get("frozen",False)
        p.start_age_history = {int(uid): segments for uid, segments in data.get("start_age_history", {}).items()}
        return p

    def submit(self, job):
        if job.key in self.jobs:
            return
        if sum(j.uid == job.uid for j in self.jobs.values()) >= MAX_JOBS:
            raise ValueError("32 unfinished jobs")
        if job.interactive:
            existing = next((j.key for j in self.jobs.values() if j.uid == job.uid and j.interactive), None)
            if existing is not None:
                raise ValueError(f"已有未结束交互作业 {existing}")
        self.jobs[job.key] = job

    def running(self):
        return [j for j in self.jobs.values() if j.state in OCCUPIED]

    def prefer(self, job):
        if job.tier == 1 or job.reason == "cancel":
            raise ValueError("请选择本人未取消的 standard 或 priority 作业")
        for other in self.jobs.values():
            if other.uid == job.uid:
                other.prefer_next = other is job

    def round_blocker(self, job, peers=None):
        """Return the owner's prior round, commitment or one-shot choice."""
        if job.tier == 1 or job.owns_round():
            return None
        preferred = None
        peers = self.jobs.values() if peers is None else peers
        for other in peers:
            if other.uid != job.uid or other is job or other.tier == 1:
                continue
            if other.round_committed():
                return other
            if other.reserved_since >= 0 and (
                    not job.backfill or self.now + job.budget() + RELEASE_ALLOWANCE > other.window):
                return other
            if other.prefer_next and other.reason != "cancel":
                preferred = other
        # A new preference never rescinds a window or handoff already promised.
        return None if job.round_committed() or job.reserved_since >= 0 else preferred

    def age_queues(self):
        queues = {}
        for j in sorted(self.jobs.values(), key=lambda j:(j.entered, j.tie())):
            ordinary = j.state == "pending" or (j.award < 0 and
                       (j.state == "starting" or j.loan and j.state in ("running", "saving")))
            if ordinary and j.eligible and j.awaiting_generation < 0:
                queues.setdefault(j.uid, []).append(j)
        return queues

    def aging(self):
        return {j.key for queue in self.age_queues().values() for j in queue[:MAX_AGING]}

    def settle_start_age(self, job, accepted):
        # A late node receipt can move the fourth aging slot to another job.
        segments = []
        identity = [job.key, job.entered]
        for start, end, order in self.start_age_history.get(job.uid, []):
            if end <= accepted or identity not in order:
                segments.append([start, end, order])
                continue
            if start < accepted:
                segments.append([start, accepted, order])
            boundary = max(start, accepted)
            revised = [item for item in order if item != identity]
            old_slots = order[:MAX_AGING]
            new_slots = revised[:MAX_AGING]
            for key, entered in old_slots + [v for v in new_slots if v not in old_slots]:
                other = self.jobs.get(key)
                if other is not None and other.entered == entered:
                    delta = int([key, entered] in new_slots) - int([key, entered] in old_slots)
                    other.age = max(0, other.age + delta * (end - boundary))
            segments.append([boundary, end, revised])
        self.start_age_history[job.uid] = segments

    def charge(self,j,delta):
        j.held+=delta
        if j.loan or j.tier==1:return
        if delta>=0:
            protected=min(j.remaining,delta)
            j.remaining-=protected
            j.borrowed+=(delta-protected)*j.n
        else:
            extension=min(j.borrowed,-delta*j.n)
            j.borrowed-=extension
            j.remaining+=-delta-extension/j.n

    def correct_interval(self,j,delta):
        if abs(delta)<1e-8:return
        self.charge(j,delta)
        size=j.n*(-math.expm1(-DECAY*abs(delta)))/(DECAY*3600)
        self.usage[j.uid]=max(0,self.usage.get(j.uid,0)+math.copysign(size,delta))

    def advance(self, now):
        dt = max(0, now-self.now)
        if not dt:
            return
        previous, self.now = self.now, now
        cards = {}
        unconfirmed = {}
        for j in self.running():
            if j.state == "starting" and j.award < 0:
                unconfirmed.setdefault(j.uid,[]).append(j.since)
        self.start_age_history = {uid: [part for part in history if part[1] > min(unconfirmed[uid])]
                                  for uid, history in self.start_age_history.items() if uid in unconfirmed}
        for uid, queue in self.age_queues().items():
            for job in queue[:MAX_AGING]:
                job.age += dt
            if uid in unconfirmed:
                order = [[job.key, job.entered] for job in queue[:MAX_AGING+len(unconfirmed[uid])]]
                history = self.start_age_history.setdefault(uid, [])
                if history and history[-1][1] == previous and history[-1][2] == order:
                    history[-1][1] = now
                else:
                    history.append([previous, now, order])
        for j in self.running():
            if j.state == "starting":
                continue
            cards[j.uid] = cards.get(j.uid, 0)+j.n
            self.charge(j,dt)
        factor = math.exp(-DECAY*dt)
        for uid in set(self.usage) | set(cards):
            self.usage[uid] = (self.usage.get(uid,0)*factor
                               + cards.get(uid,0)*(-math.expm1(-DECAY*dt))/(DECAY*3600))

    def score_parts(self, j):
        c = sum(k.n for k in self.running() if k.uid == j.uid and k.state != "starting")
        u = self.usage.get(j.uid, 0)
        return j.age/3600, u, c

    def score(self, j):
        w,u,c = self.score_parts(j)
        return w + USAGE_BONUS/(1+u/USAGE_SCALE) - c/CARD_SCALE

    def order(self, j):
        if j.remaining > 0 and j.award >= 0:
            return j.tier, 0, j.award, j.tie()
        if j.intent or (j.n >= 2 and j.reserved_since >= 0):
            return j.tier, 1, j.reserved_since if j.reserved_since >= 0 else j.entered, j.tie()
        return j.tier, 2, -self.score(j), j.entered, j.tie()

    def peer_loan_due(self, req, victim):
        if not victim.loan_windows or any(w["job"] == req.key for w in victim.loan_windows):
            return True
        if self.order(req) >= self.order(victim):
            return False
        if req.state == "restore":
            return True
        # A different peer cannot recall a loan just to fill the same outstanding
        # window again. Once the sponsor has started elsewhere, normal order applies.
        for window in victim.loan_windows:
            sponsor = self.jobs.get(window["job"])
            if sponsor and sponsor.eligible and sponsor.state in ("pending","restore"):
                return False
        return True

    def can_take(self, req, victim):
        if victim.state != "running" or victim is req or victim.tier == 1:
            return False
        if req.tier == 1 and req.mode == "wait":
            return False
        if req.tier != victim.tier:
            return req.tier < victim.tier
        return self.peer_loan_due(req, victim) if victim.loan else victim.remaining <= 0

    def victim_key(self, victims, spill):
        categories = [0]*6
        protected = []
        over = 0
        for v in victims:
            k = 2 if v.loan else (0 if v.remaining > 0 else 1)
            categories[(v.tier-2)*3+k] += 1
            if k == 0:
                protected.append(v)
            if k == 1:
                over += v.borrowed
        return (categories, sorted((v.cuts for v in protected), reverse=True), -over, spill,
                sorted((v.since for v in protected)), sorted(v.tie() for v in victims))

    def proposal(self, j, allowed, may_reclaim):
        busy = 0
        candidates = []
        target = j.mask if j.loan and j.state == "running" else j.fixed
        if target & ~allowed:
            return None
        for owner in self.running():
            if owner is j:
                continue
            busy |= owner.mask
            if may_reclaim and self.can_take(j,owner) and owner.mask & allowed:
                candidates.append(owner)
        free = allowed & ~busy
        if target:
            if not target & ~free:
                return target, []
            victims = [v for v in candidates if v.mask & target]
            cover = free
            for v in victims:
                cover |= v.mask
            return (target,victims) if not target & ~cover else None
        if count(free) >= j.n:
            return take(free,j.n), []
        deficit = j.n-count(free)
        if sum(count(v.mask & allowed) for v in candidates) < deficit:
            return None
        # For equal coverage, the victim ordering is stable under adding the
        # same later job: category counts add and the sorted tie-breakers merge.
        # Keep the best group for each covered-device count, capping at demand.
        best = {0: ([], 0)}
        for victim in candidates:
            supplied = count(victim.mask & allowed)
            for coverage, (group, released) in list(best.items()):
                if coverage == deficit:
                    continue
                total = min(deficit, coverage + supplied)
                combined = [*group, victim]
                mask = released | victim.mask
                previous = best.get(total)
                if previous is None or self.victim_key(combined, count(mask)) < self.victim_key(previous[0], count(previous[1])):
                    best[total] = combined, mask
        group, released = best[deficit]
        return free | take(released & allowed, deficit), group

    def device_times(self, j, allowed):
        when = {i:self.now for i in ids(allowed)}
        for owner in self.running():
            if owner is j:
                continue
            delay = owner.budget()
            if owner.state in ("saving","ending") and owner.deadline >= 0:
                delay = min(delay,max(0,owner.deadline-self.now))
            elif owner.state in ("starting","running") and owner.tier!=1:
                # Native launch acknowledgement can take a scheduling cycle. The
                # reservation must retain the treatment already promised at dispatch.
                if j.tier<owner.tier and j.mode!="wait":
                    delay=0
                elif j.tier==owner.tier:
                    protected=owner.remaining
                    if owner.state=="starting" and owner.award<0 and not owner.loan:
                        protected=GUARANTEE[owner.n]
                    if not owner.loan:
                        delay=min(delay,protected)
                    elif self.peer_loan_due(j,owner):
                        delay=0
            for i in ids(owner.mask & allowed):
                when[i] = self.now+delay
                if owner.state == "starting":
                    for window in owner.fit_windows:
                        if window["job"] == j.key and i in window["devices"]:
                            when[i] = min(when[i], window["window"])
        return when

    def reservation(self, j, allowed):
        when = self.device_times(j, allowed)
        if j.fixed:
            goal = j.fixed
        else:
            ordered = sorted(when, key=lambda i:(when[i], not bool(j.reserved_mask & (1 << i)), i))
            goal = sum(1 << i for i in ordered[:j.n])
            if j.reserved_mask and not j.reserved_mask & ~allowed and count(goal) == j.n:
                # Retain this placement if it still gives the earliest whole-set window.
                if max(when[i] for i in ids(j.reserved_mask)) <= max(when[i] for i in ids(goal)):
                    goal = j.reserved_mask
        if count(goal) < j.n or goal & ~allowed:
            return goal, math.inf
        return goal, max(when[i] for i in ids(goal))

    def loan_sources(self, mask, windows):
        return [dict(job=holder.key, devices=ids(mask & wanted),
                     window=when if math.isfinite(when) else None)
                for wanted,when,holder in windows if mask & wanted]

    def coexist(self, j, windows, allowed, free, other_claims):
        """Place all earlier device sets and this free-card request together.

        Each claim has one vertex per Device. An augmenting path may move an
        earlier flexible claim only onto IDs available by its original window.
        """
        target = j.mask if j.state == "running" else j.fixed
        available = free & allowed & (target or ALL)
        if count(available) < j.n:
            return None
        choices = []
        for wanted, when, holder in windows:
            if holder.intent or holder.fixed or not math.isfinite(when):
                choices.append(ids(wanted))
            else:
                times = self.device_times(holder, ALL & ~self.offline)
                choices.append(sorted((i for i,t in times.items() if t <= when + 1e-6
                                       and not (other_claims & ~wanted) & (1 << i)),
                                      key=lambda i:(not bool(wanted & (1 << i)), i)))
        choices.append(ids(available))
        owner = {}
        def place(index, visited):
            for device in choices[index]:
                if device in visited:
                    continue
                visited.add(device)
                previous = owner.get(device)
                if previous is None or place(previous, visited):
                    owner[device] = index
                    return True
            return False
        for index, (_, _, holder) in enumerate([*windows, (0, self.now, j)]):
            for _ in range(holder.n):
                if not place(index, set()):
                    return None
        masks = [0] * len(choices)
        for device, index in owner.items():
            masks[index] |= 1 << device
        return masks

    def ordinary_decision(self, before=None, interactive=None, placement=0):
        if self.frozen:
            return None
        self.waits = {}
        windows = []
        running = self.running()
        occupied = self.offline
        stable_busy = self.offline
        for other in running:
            occupied |= other.mask
            if other.state not in ("saving", "ending"):
                stable_busy |= other.mask
        candidates = []
        idle_borrowers = []
        by_user = {}
        for j in self.jobs.values():
            by_user.setdefault(j.uid, []).append(j)
            if j.eligible and j.awaiting_generation < 0 and j.reason != "cancel" and (
                    j.state in ("pending","restore") or (j.state == "running" and j.loan)):
                if j.intent & stable_busy:
                    j.intent = 0
                candidates.append(j)
            else:
                j.intent = 0
                j.clear_window()
        candidates.sort(key=self.order)
        if interactive is not None and before in candidates and interactive in candidates:
            candidates.remove(interactive)
            candidates.insert(candidates.index(before), interactive)
        for j in candidates:
            j.wait_reason = ""
            if j.retry_at > self.now:
                j.wait_reason = f"原生 Slurm 等待 {j.start_reason}，稍后重试"
                j.clear_window()
                continue
            if j.state in ("pending", "restore"):
                j.fit_windows = []
                j.last_formal_start = -1
            # A promised handoff consumes the same personal and array slot that
            # its start will consume. A restore may inherit that slot only when
            # it can start on the very same, fully released set of Devices.
            claims = [other for other in candidates if other is not j and other.intent]
            same_user = [v for v in running if v.uid == j.uid]
            family = j.key.partition("_")[0] + "_"
            same_array = [v for v in running if v.key.startswith(family)]
            def has_slot(omit=None):
                if j.state == "running":
                    return True
                promises = [v for v in claims if v is not omit]
                if len(same_user) + sum(v.uid == j.uid for v in promises) >= MAX_RUNNING:
                    return False
                return not (j.array_limit and "_" in j.key and len(same_array) +
                            sum(v.key.startswith(family) for v in promises) >= j.array_limit)
            if j.budget() <= 0:
                return "finish", j, 0, []
            if not has_slot():
                if j.state == "restore":
                    for v in claims:
                        if (v.uid == j.uid and v.tier == j.tier and v.state == "pending" and
                                count(v.intent) == j.n and (not j.fixed or j.fixed == v.intent)
                                and not occupied & v.intent and has_slot(v)
                                and not any(w & v.intent for w, _, _ in windows)):
                            return "start", j, v.intent, []
                j.wait_reason = ("已达个人 8 份运行上限或名额正在交接" if
                                 len(same_user)+sum(v.uid == j.uid for v in claims) >= MAX_RUNNING
                                 else "等待数组并发名额")
                j.clear_window()
                continue
            blocker = self.round_blocker(j, by_user[j.uid])
            if blocker is not None:
                j.wait_reason = ("等待本人的保障名额 · Job " if blocker.round_committed() or blocker.reserved_since >= 0
                                 else "本人的下轮首选为 Job ") + blocker.key
                if j.reserved_since >= 0:
                    windows.append((j.reserved_mask, math.inf, j))
                    self.waits[j.key] = (j.reserved_mask, math.inf, [])
                if j.state == "pending" and j.backfill and j.reserved_since < 0:
                    idle_borrowers.append(j)
                continue
            if j.intent:
                if not occupied & j.intent and not any(m & j.intent for m,_,_ in windows):
                    return "start", j, j.intent, []
                if any(v.mask & j.intent and v.state in ("saving","ending") for v in running):
                    _, when = self.reservation(j, j.intent)
                    windows.append((j.intent, when, j))
                    self.waits[j.key] = (j.intent, when, [])
                    j.wait_reason = "等待已通知的作业交还 Device"
                    continue
                j.intent = 0
            if j.tier == 1 and j.mode == "preempt" and any(
                    holder.mode == "wait" and not holder.intent and holder.reserved_since < 0
                    for _, _, holder in windows):
                allowed_reclaim = ALL & ~self.offline
                for wanted, _, holder in windows:
                    if holder.mode != "wait" or holder.intent or holder.reserved_since >= 0:
                        allowed_reclaim &= ~wanted
                for holder in claims:
                    allowed_reclaim &= ~holder.intent
                reclaim = self.proposal(j, allowed_reclaim, True)
                if reclaim and reclaim[1]:
                    return "reclaim", j, reclaim[0], reclaim[1]
            if windows and not j.backfill:
                self.waits[j.key] = (j.fixed, math.inf, [v.key for _,_,v in windows])
                j.wait_reason = "已关闭回填，等正常轮次"
                j.clear_window()
                continue
            allowed = ALL & ~self.offline
            if placement and j is interactive:
                allowed &= placement
            committed = 0
            for holder in claims:
                committed |= holder.intent
                can_supersede = (j.tier < holder.tier or
                                 (j.tier == holder.tier and j.state == "restore" and
                                  self.order(j) < self.order(holder)))
                if not can_supersede:
                    allowed &= ~holder.intent
            avoid = 0
            other_claims = 0
            conflicts = []
            fits = []
            for mask, when, holder in windows:
                if holder.intent:
                    allowed &= ~mask
                can_return = holder.mode != "wait" and j.tier != 1 and holder.tier <= j.tier
                if (holder.intent or not math.isfinite(when) or not can_return
                        or self.now + j.budget() + RELEASE_ALLOWANCE > when):
                    avoid |= mask
                    conflicts.append((mask, when, holder))
                else:
                    other_claims |= mask
                    fits.append((mask, when, holder))
            # Try unused Devices first. A flexible reservation can be moved
            # without changing its time, e.g. 8 + fixed 4 at the same window.
            free = ALL & ~(occupied & ~(j.mask if j.state == "running" else 0))
            prop = self.proposal(j, allowed & ~avoid, False)
            if not prop and conflicts and any(not h.fixed and not h.intent and math.isfinite(t)
                                              for _,t,h in conflicts):
                placements = self.coexist(j, conflicts, allowed, free, other_claims)
                if placements:
                    for mask, (_, when, holder) in zip(placements, conflicts):
                        if holder.reserved_since >= 0:
                            holder.reserved_mask = mask
                    prop = placements[-1], []
            personal_windows = [v for v in by_user[j.uid] if v is not j and v.reserved_since >= 0
                                and v.tier != 1] if j.tier != 1 else []
            if not prop and not personal_windows:
                # Earlier reservations protect their sets. Independent Devices
                # remain available for a legal, whole-job reclaim.
                prop = self.proposal(j, allowed & ~(avoid | other_claims | committed), True)
            loan = False
            if not prop and conflicts:
                unreturnable = 0
                for wanted, _, holder in conflicts:
                    if holder.mode == "wait" or j.tier == 1 or holder.tier > j.tier:
                        unreturnable |= wanted
                prop = self.proposal(j, allowed & ~(unreturnable | committed), False)
                loan = bool(prop and prop[0] & avoid)
            if prop:
                mask, victims = prop
                if victims:
                    return "reclaim", j, mask, victims
                if loan:
                    j.loan_windows = self.loan_sources(mask, windows)
                if j.state != "running":
                    if not loan:
                        j.fit_windows = self.loan_sources(mask, fits)
                        deadlines = [w["window"] for w in j.fit_windows]
                        if j.tier != 1 and not j.owns_round():
                            deadlines.extend(v.window for v in personal_windows)
                        if deadlines:
                            j.last_formal_start = min(deadlines) - j.budget() - RELEASE_ALLOWANCE
                    return "loan" if loan else "start", j, mask, []
                if not loan:
                    return "promote", j, mask, []
            if j.state == "running" or personal_windows:
                continue
            # Promise a dated window only on a complete uncommitted set.
            # An undated waiter may still lend otherwise-idle cards temporarily.
            used = 0
            for mask, _, _ in windows:
                used |= mask
            mask, when = self.reservation(j, allowed & ~used)
            if math.isfinite(when):
                if j.n >= 2:
                    if j.reserved_since < 0:
                        j.reserved_since = self.now
                    j.reserved_mask, j.window = mask, when
                else:
                    j.clear_window()
                prior = []
            else:
                j.clear_window()
                mask, device_time = self.reservation(j, allowed)
                prior = [h.key for wanted,_,h in windows if wanted & mask]
                when = math.inf if prior else device_time
            self.waits[j.key] = (mask, when, prior)
            windows.append((mask, when, j))
            j.wait_reason = "等待前序作业 " + ",".join(prior) if prior else "等待 Device " + ",".join(map(str,ids(mask)))
        # These jobs may fill idle Devices, after all ordinary awards, recalls
        # and reservations have been considered. They cannot request a recall.
        free = ALL & ~occupied
        for holder in candidates:
            free &= ~holder.intent
        for j in idle_borrowers:
            peers = by_user[j.uid]
            admissions = [v for v in peers if v.state in OCCUPIED or v.intent]
            # Keep the last available admission for a waiting restore, chosen
            # job or promised whole set. A borrower could otherwise run forever
            # on disjoint Devices and prevent the rightful job from returning.
            due = [v for v in peers if v is not j and v.state in ("pending","restore")
                   and not v.intent and v.reason != "cancel" and
                   (v.owns_round() or v.reserved_since >= 0 or v.prefer_next and v.eligible)]
            if due and len(admissions) + 1 >= MAX_RUNNING:
                continue
            if j.array_limit and "_" in j.key:
                family = j.key.partition("_")[0] + "_"
                if (any(v.key.startswith(family) for v in due)
                        and sum(v.key.startswith(family) for v in admissions) + 1 >= j.array_limit):
                    continue
            allowed = free
            for wanted, _, holder in windows:
                if holder.mode == "wait" or holder.tier > j.tier:
                    allowed &= ~wanted
            target = j.fixed or take(allowed, min(j.n, count(allowed)))
            if target & ~allowed or count(target) != j.n:
                continue
            j.loan_windows = self.loan_sources(target, windows)
            return "loan", j, target, []
        return None

    def simultaneous_starts(self, first):
        """Project the rest of this dispatch pass before any new node acknowledgement."""
        starts = {}
        decision = first
        while decision:
            op, job, mask, victims = decision
            if op in ("start", "loan"):
                if op == "start":
                    starts[job.key] = mask
                job.state, job.mask, job.loan = "starting", mask, op == "loan"
                job.intent = 0
                job.clear_window()
            elif op == "promote":
                starts[job.key] = mask
                self.allocate(job, mask)
            elif op == "reclaim":
                job.intent = mask
                for other in victims:
                    self.request_return(other, job.key)
            else:
                # The controller waits for native completion before allocating again.
                break
            decision = self.ordinary_decision()
        return starts

    def may_defer(self, script, uid):
        reservations = [j for j in self.running() if j.state == "starting"
                        and any(d["job"] == script.key for d in j.pending_deferrals)]
        recent = sum(d["uid"] == uid and d["at"] > self.now - DEFERRAL_WINDOW for d in script.deferrals)
        return (len(script.deferrals) + len(reservations) < MAX_DEFERRALS and
                recent + sum(j.uid == uid for j in reservations) < MAX_USER_DEFERRALS)

    def decide(self):
        # Only a persisted dispatch in "starting" reserves allowance. A failed
        # pre-dispatch command must not carry a previous plan into a later start.
        for job in self.jobs.values():
            if job.state in ("pending", "restore") and job.pending_deferrals:
                job.pending_deferrals = []
                job.preference_reason = ""
        ordinary = self.ordinary_decision()
        if not ordinary:
            return ordinary
        op, first, _, _ = ordinary
        if op != "start" or first.interactive or self.order(first)[1] != 2:
            return ordinary
        candidates = sorted((j for j in self.jobs.values()
                             if j.interactive and j.tier == first.tier and j.state == "pending"
                             and j.eligible and j.awaiting_generation < 0 and self.order(j) > self.order(first)),
                            key=self.order)
        if not candidates:
            return ordinary

        free = ALL & ~self.offline
        for holder in self.running():
            free &= ~holder.mask
        candidates = [j for j in candidates if count(free & (j.fixed or ALL)) >= j.n]
        if not candidates:
            return ordinary
        baseline = deepcopy(self)
        starts = baseline.simultaneous_starts(baseline.ordinary_decision())
        for request in candidates:
            protected = 0
            occupied = 0
            for key, mask in starts.items():
                job = self.jobs[key]
                if job.tier != first.tier or job is request:
                    continue
                occupied |= mask
                if (job.interactive or job.state != "pending" or self.order(job)[1] != 2
                        or not self.may_defer(job, request.uid)):
                    protected |= mask

            # Prefer unused IDs, then compatible IDs that preserve protected placements.
            placements = dict.fromkeys((free & ~occupied, free & ~protected, free))
            for placement in placements:
                if count(placement & (request.fixed or ALL)) < request.n:
                    continue
                trial = deepcopy(self)
                selected = trial.jobs[request.key]
                decision = trial.ordinary_decision(trial.jobs[first.key], selected, placement)
                if not decision or decision[0] != "start" or decision[1] is not selected:
                    continue
                alternate = trial.simultaneous_starts(decision)
                missing = [self.jobs[k] for k in starts if k not in alternate and self.jobs[k].tier <= first.tier]
                if any(j.tier != first.tier or j.interactive or j.state != "pending" or
                       self.order(j)[1] != 2 or not self.may_defer(j, request.uid) for j in missing):
                    request.preference_reason = "按普通顺序等待，前面的作业应先获配或已达到让位次数上限"
                    continue
                result = self.ordinary_decision(first, request, placement)
                request.pending_deferrals = [dict(job=j.key, uid=j.uid) for j in missing]
                request.preference_reason = ("同档交互优先，脚本作业 " + ", ".join(j.key for j in missing) + " 让位"
                                             if missing else "与前序作业可以同时获配")
                return result
        return ordinary

    def allocate(self,j,mask,loan=False,actual_start=None):
        if any(other is not j and other.mask&mask for other in self.running()):
            raise ValueError("overlapping allocations")
        # A dispatched formal start already owns its slot. A new allocation or
        # in-place promotion must still qualify at the point of award.
        if not loan and j.award < 0 and j.state != "starting" and self.round_blocker(j):
            if not j.backfill:
                raise ValueError("formal guarantee unavailable")
            loan = True
        accepted = self.now if actual_start is None else actual_start
        if j.last_formal_start >= 0 and accepted > j.last_formal_start:
            loan = True
            j.loan_windows = j.fit_windows
        if j.state == "starting" and not loan and j.award < 0:
            self.settle_start_age(j, accepted)
        j.fit_windows, j.last_formal_start = [], -1
        confirmed = [] if loan else j.pending_deferrals
        for item in confirmed:
            script = self.jobs.get(item["job"])
            if script is not None:
                script.deferrals.append(dict(uid=j.uid, job=j.key, at=self.now if actual_start is None else actual_start))
        j.pending_deferrals = []
        if j.state != "running":
            j.since = self.now
        j.clear_window()
        if not loan:
            j.loan_windows = []
        j.notified = False
        j.notice_status, j.notice_retry_at = "", -1
        j.retry_at, j.retry_delay, j.start_reason = -1, 0, ""
        j.notice_at, j.return_reason, j.withdrawn_until, j.withdrawn_at = -1, "", -1, -1
        j.mask, j.loan, j.state, j.wait_reason = mask, loan, "running", ""
        j.deadline, j.reason, j.intent = -1, "", 0
        if not loan and j.award < 0:
            j.award, j.remaining = accepted, GUARANTEE[j.n] if j.tier != 1 else 0
            j.prefer_next = False
            j.cuts, j.borrowed = 0,0

        return confirmed

    def request_return(self,j,reason):
        if j.state in ("saving","ending"):
            return
        j.state,j.reason = "saving",reason
        j.deadline = self.now + min(GRACE_SECONDS, j.budget())

    def release(self,j,again):
        j.clear_window()
        j.loan_windows = []
        j.fit_windows, j.last_formal_start = [], -1
        j.intent = 0
        j.previous,j.mask = j.mask,0
        if not again or j.interactive or j.budget() <= 0:
            self.jobs.pop(j.key,None)
            return
        if j.remaining > 0 and j.award >= 0:
            j.state = "restore"
            if not j.loan:
                j.cuts += 1
        else:
            if not j.loan:
                j.age, j.entered = 0, self.now
            j.state,j.award,j.borrowed = "pending",-1,0
        j.loan,j.since,j.deadline,j.reason = False,-1,-1,""
        j.restarts += 1
