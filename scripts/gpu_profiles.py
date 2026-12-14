"""Read 27.2 layout registrations from a single Linux source revision.

An identity match alone does not start a GPU. Require a corresponding
initialization record. Unknown source shapes stay unverified.
"""
import re


def board_map(makefile):
    boards = {}
    for soc, board in re.findall(r'\b(t\d+)-([a-z]\d+[a-z]*)\.dtb\b', makefile):
        if boards.setdefault(board, soc) != soc:
            raise ValueError('ambiguous board mapping')
    if not boards:
        raise ValueError('no Apple DTB targets')
    return boards


def code(text):
    return re.sub(r'//[^\n]*|/\*.*?\*/', '', text, flags=re.S)


def layouts(read):
    """read takes a path relative to drivers/gpu/drm and returns '' if absent."""
    driver = code(read('asahi/driver.rs'))
    alternate = code(read('aurora/driver.rs'))
    if not driver and not alternate:
        raise ValueError('no GPU driver source')
    profiles = set()
    if driver:
        def source(name):
            return code(read('asahi/' + name + '.rs'))

        # The older families have per-part records with Rust struct updates.
        records = {}
        for family in ('t600x', 't602x', 't8103', 't8112'):
            text = source('hw/' + family)
            if 'const HWCONFIG:' in text:
                text = text.replace('const HWCONFIG:', 'const HWCONFIG_' + family.upper() + ':')
            for number, body in re.findall(r'const HWCONFIG_T(\d+): [^\n]*?\{(.*?)\n\};', text, re.S):
                own = re.search(r'\bv27_2:\s*(Some\(|None)', body)
                parent = re.search(r'\.\.HWCONFIG_T(\d+)\s*$', body)
                records[number] = (bool(own and own[1] == 'Some('), parent[1] if parent and not own else None)
        for number in records:
            key = number
            for _ in range(len(records)):
                present, key = records.get(key, (False, None))
                if present:
                    profiles.add('t' + number)
                if not key:
                    break

        g16 = source('g16/hw')
        # G16 moved from optional InitData to direct references in both
        # per-chip layouts and the shared FW_26B123 layout.
        initdata = re.compile(r'\binitdata:\s*(?:Some\([^)]*26B123|&(?:\w+::)*initdata::\w*26B123\b\s*,)')
        common = re.search(r'const FW_26B123: [^\n]+\{(.*?)\n\};', g16, re.S)
        for soc, body in re.findall(r'\bmod (t\d+)\s*\{(.*?)\n\}', g16, re.S):
            # Only use the shared layout if the part actually refers to it.
            if initdata.search(body) or (
                common and re.search(r'layouts:\s*&\[[^\]]*&FW_26B123\b', body)
                and initdata.search(common[1])
            ):
                profiles.add(soc)
        for soc in ('t6040', 't6041', 't8140', 't8142'):
            if re.search(r'config:\s*Some\(&CONFIG_26B123\)', source('hw/' + soc)):
                profiles.add(soc)
        if 'variant: &crate::g17::fw::variant::V26B123_M5' in source('hw/t6050'):
            profiles.add('t6050')
        if 'profile: RootProfile::J873G18G26B123' in source('g18/fw/initdata'):
            profiles.add('t8152')
        # The G17 family uses a block-compatible match across its parts.
        driver += source('g16/mod') + source('g18/probe')
        matches = set(re.findall(r'apple,agx-(t\d+)"', driver))
        if 'gpu,t6050"' in driver:
            matches.add('t6050')
        profiles.intersection_update(matches)
    if alternate:
        # During cutover require the alternate driver's own match, chip
        # descriptor and InitData builder. Do not borrow a stock layout.
        chips = code(read('aurora/chip.rs'))
        init = code(read('aurora/initdata.rs'))
        for soc in re.findall(r'apple,agx-t(\d+)"', alternate):
            if (re.search(r'\bclassic_42\(\s*"[^"]*",\s*0x' + soc + r'\b', chips)
                    and re.search(r'\bfn \w*classic\w*\(', init)):
                profiles.add('t' + soc)
    return profiles
