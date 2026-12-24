"""Parser for the validated npu-smi info inventory and process tables."""
import ctypes
import re


def data_device(device):
    return f"/dev/davinci{device}"


def device_paths(site):
    return [data_device(i) for i in range(site["devices"])] + [
        "/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc",
    ]


def parse_devices(text):
    mapping, devices, processes, covered = {}, {}, [], set()
    card = None
    process_table = False
    usage_columns = False
    for line in text.splitlines():
        if not line.strip().startswith('|'):
            continue
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if re.fullmatch(r'Chip\s+Phy-ID', cells[0]):
            usage_columns = (len(cells) == 3 and cells[2].split() ==
                             ['AICore(%)', 'Memory-Usage(MB)', 'HBM-Usage(MB)'])
            continue
        if 'Process id' in cells:
            if not re.fullmatch(r'NPU\s+Chip', cells[0]):
                raise ValueError('Unsupported NPU process table')
            process_table = True
            continue
        if process_table:
            empty = re.fullmatch(r'No running processes found in NPU\s+(\d+)', cells[0])
            if empty:
                covered.add(int(empty[1]))
            elif re.match(r'^\d', cells[0]):
                pair = re.fullmatch(r'(\d+)\s+(\d+)', cells[0])
                if not pair or len(cells) < 4 or not cells[1].isdigit() or int(cells[1]) <= 0:
                    raise ValueError('Unrecognized NPU process row')
                key = (int(pair[1]), int(pair[2]))
                if key not in mapping:
                    raise ValueError('NPU process has no physical mapping')
                processes.append((int(cells[1]), mapping[key]))
                covered.add(key[0])
            elif cells[0] and not set(cells[0]) <= {'-', '+', '='}:
                raise ValueError('Unexpected NPU process-table message')
        else:
            board = re.fullmatch(r'(\d+)\s+(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]+', cells[0])
            pair = re.fullmatch(r'(\d+)\s+(\d+)', cells[0])
            if board:
                card = int(board[1])
            elif pair:
                if card is None or len(cells) < 2 or not re.fullmatch(r'[0-9A-Fa-f:.]+', cells[1]):
                    raise ValueError('Unrecognized NPU chip row')
                key, physical = (card, int(pair[1])), int(pair[2])
                if key in mapping or physical in mapping.values():
                    raise ValueError('Duplicate NPU chip mapping')
                mapping[key] = physical
                core = hbm = None
                if usage_columns and len(cells) == 3:
                    # Keep ownership available even when a usage field reports NA.
                    fields = cells[2].split(None, 1)
                    if fields and fields[0].isdigit() and int(fields[0]) <= 100:
                        core = int(fields[0])
                    pairs = re.fullmatch(r'\S+\s*/\s*\S+\s+(\d+)\s*/\s*(\d+)', fields[1]) if len(fields) == 2 else None
                    if pairs and 0 <= int(pairs[1]) <= int(pairs[2]) and int(pairs[2]) > 0:
                        hbm = [int(pairs[1]), int(pairs[2])]
                devices[physical] = {'core': core, 'hbm': hbm}
            elif re.match(r'^\d', cells[0]):
                raise ValueError('Unrecognized NPU hardware row')
    if not mapping or not process_table or covered != {key[0] for key in mapping}:
        raise ValueError('Incomplete NPU device/process tables')
    return devices, sorted(set(processes))


def runtime_ids(current, site):
    try:
        acl=ctypes.CDLL(site["runtime_library"])
        get_physical_id = acl.aclrtGetPhyDevIdByUserDevId
    except (OSError, AttributeError):
        return None
    rc=acl.aclInit(None)
    if rc not in (0,100002):
        raise RuntimeError(f"aclInit: {rc}")
    initialized=rc==0
    try:
        n=ctypes.c_uint()
        if acl.aclrtGetDeviceCount(ctypes.byref(n)) or not 0 < n.value <= site["devices"]:
            raise RuntimeError("CANN device inventory unavailable")
        mapping = []
        for ordinal in range(n.value):
            host=ctypes.c_int(-1)
            rc=get_physical_id(ordinal,ctypes.byref(host))
            if rc or host.value not in current: raise RuntimeError("CANN/GRES mapping mismatch")
            mapping.append(dict(logical_id=ordinal, host_id=host.value))
        if len(set(d["host_id"] for d in mapping)) != len(mapping):
            raise RuntimeError("duplicate CANN device mapping")
        return mapping
    finally:
        if initialized: acl.aclFinalize()


def show_runtime_ids(current, site):
    mapping = runtime_ids(current, site)
    if mapping is None:
        print("加载匹配的 CANN 运行时后可查看应用编号 / load a compatible runtime for application ordinals")
        return
    for device in mapping:
        print("npu:{} → Device {}".format(device["logical_id"], device["host_id"]))


def parse_uda(text, count):
    """Recognize only ready, local, real UDA entities. Never infer sharing from idleness."""
    result = {i: {"state": "unknown", "namespaces": None} for i in range(count)}
    seen = set()
    for block in re.split(r"(?m)(?=^[ \t]*udevid\s+\d+\b)", text):
        header = re.match(r"[ \t]*udevid\s+(\d+)\b([^\n]*)", block)
        if not header:
            continue
        i = int(header[1])
        if i not in result:
            continue
        if i in seen:
            result[i] = dict(state="unknown", namespaces=None)
            continue
        seen.add(i)
        if not (re.search(r"\btype\(davinci entity near real\)", header[2])
                and re.search(r"\bstatus\s+'ready(?:,\s*sia)?'", header[2])
                and re.search(rf"\badded_udevid\s+{i}\b", header[2])):
            continue
        shared = re.findall(r"(?m)^[ \t]*shared dev used by ns id:[ \t]*([^\n]*)$", block)
        exclusive = re.search(r"has used by container,\s*ns id\b", block)
        if len(shared) == 1 and not exclusive:
            ids = shared[0].split()
            if all(v.isdecimal() and len(v) < 10 for v in ids):
                result[i] = dict(state="shared", namespaces=sorted(set(map(int, ids))))
        elif not shared and exclusive:
            result[i]["state"] = "exclusive_in_use"
    return result


def uda_devices(count):
    try:
        with open("/proc/uda/udevice") as stream:
            return parse_uda(stream.read(), count)
    except (OSError, ValueError):
        return {i: dict(state="unknown", namespaces=None) for i in range(count)}
