"""Synthetic receipts for isolated release tests. No machine data or real boots."""

from hashlib import sha256
import json
import re


# Public FWABI combinations only, grouped by core counts. See docs/RELEASING.md.
CPU_VARIANTS = {
    '10c-10g': 'j604 j624 j704 j713 j715 j773g j813 j815 j833ct',
    '10c-14g': 'j314s',
    '10c-16g': 'j314s j316s j414s j474s',
    '10c-24g': 'j314c j316c j375c',
    '10c-32g': 'j314c j316c j375c',
    '10c-8g': 'j713 j813',
    '11c-14g': 'j514s',
    '12c-12g': 'j804 j833ct j873g',
    '12c-16g': 'j614s j773s',
    '12c-18g': 'j514s j516s',
    '12c-19g': 'j414s j416s j474s',
    '12c-30g': 'j414c j416c j475c',
    '12c-38g': 'j414c j416c j475c',
    '14c-20g': 'j614s j616s j773s',
    '14c-30g': 'j514m j516m',
    '14c-32g': 'j575c j614c j616c',
    '15c-16g': 'j714s j873s k114s',
    '16c-40g': 'j514c j516c j575c j614c j616c',
    '18c-20g': 'j714s j716s j873s k114s k116s',
    '18c-32g': 'j714c j716c j775c k114c k116c',
    '18c-40g': 'j714c j716c j775c k114c k116c',
    '20c-48g': 'j375d',
    '20c-64g': 'j375d',
    '24c-60g': 'j180d j475d',
    '24c-76g': 'j180d j475d',
    '28c-60g': 'j575d',
    '30c-64g': 'j775d',
    '32c-80g': 'j575d',
    '36c-80g': 'j775d',
    '6c-5g': 'j700',
    '8c-10g': 'j413 j415 j434 j473 j493 j504 j613 j615',
    '8c-14g': 'j314s',
    '8c-7g': 'j313 j457',
    '8c-8g': 'j274 j293 j313 j413 j433 j456 j613 j623',
}


def first_start(payload='a' * 64, menu='grub', *, metadata=None):
    def digest(label):
        return sha256((payload + label).encode()).hexdigest()

    base = dict(kernel_release='7.4-test', status='pass', payload_sha256=payload, stages=['stage2', 'u-boot', 'menu', 'kernel'],
                stage1_template_sha256=digest("template"), menu=menu, menu_sha256=digest(menu))
    emulation = []
    for cpu, boards in CPU_VARIANTS.items():
        for board in boards.split():
            variants = ['default'] if board != 'j700' else [
                'reader-ave', 'reader-ave1', 'noreader-ave', 'noreader-ave1']
            for variant in variants:
                case = board + cpu + variant
                emulation.append(dict(base, board=board, cpu_variant=cpu, variant=variant,
                                      linux_cpu_count=int(cpu.partition("c")[0]),
                                      boot_sha256=digest(board), adt_sha256=digest('adt' + case),
                                      handoff_sha256=digest('handoff' + case), uboot_sha256=digest('uboot'),
                                      log_sha256=digest('log' + menu + (metadata or '') + case), regressions=[]))
    lab = dict(base, lab='ryan-lab', board='j473', stage1_sha256=digest('stage1'),
               system_firmware='27.2', stub_firmware='27.2', stage2='1.0.0b23.2-test',
               observed_at='2026-12-27T04:35:00+00:00',
               esp_clean_sha256=digest('esp-clean' + menu + (metadata or '')),
               boot_sha256=digest('j473'), log_sha256=digest('lab' + menu + (metadata or '')), returned=True,
               root_type='btrfs', root_path='/root', watchdog=True, one_shot=True, internal_ssd=True)
    proof = dict(schema=1, payload_sha256=payload, emulation=emulation, lab=lab)
    if metadata is not None:
        proof['metadata_sha256'] = metadata
    return proof


def write_qa(root, items, payload='a' * 64, *, metadata=None):
    boards = {'M1': 'j316s', 'M2': 'j473', 'M3': 'j615', 'M4': 'j713', 'M5': 'k114s',
              'A18 Pro': 'j700', 'M6': 'k114x'}
    families = {family: dict(status='pass', lab='ryan-lab', board=board, evidence='fixture')
                for family, board in boards.items()}
    families['A18 Pro'].update(display_driver='appledrm', backlight_sysfs=True,
                               external_dp=True, wifi=True, input=True, speakers_granted=True)
    profiles = {}
    for item in items:
        profile = re.match(r'payload-(.+?)-[0-9]+', item['tag'])[1]
        menu = 'limine' if profile.startswith(('arch-', 'omarchy-')) else 'grub'
        proof = first_start(payload, menu, metadata=metadata[profile] if metadata is not None else None)
        profiles[profile] = dict(item, families=families, first_start=proof)
    path = root / 'test-qa.json'
    path.write_text(json.dumps({'schema': 1, 'profiles': profiles}))
    return path
