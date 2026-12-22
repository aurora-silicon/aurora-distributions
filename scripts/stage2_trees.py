"""Device trees inside an Aura Stage 2 image, and the faults that stop a Mac before Linux."""
import struct

# M2 Pro, M2 Max, M2 Ultra. Their SEP takes 32-bit addresses, which its DART translates at 1 TiB.
T602X = {'apple,t6020', 'apple,t6021', 'apple,t6022'}
SEP_WINDOW = {'apple,dma-range': struct.pack('>2Q', 0x4000, 0xffff0000),
              'apple,dma-offset': struct.pack('>Q', 1 << 40)}


def trees(image):
    """Each device tree as a list of (node path, properties)."""
    at = 0
    while (at := image.find(b'\xd0\x0d\xfe\xed', at)) >= 0:
        size, structure, strings, _, version = struct.unpack_from('>5I', image.ljust(at + 40, b'\0'), at + 4)
        if version == 17 and 40 < size <= len(image) - at and structure < size and strings < size:
            yield nodes(image[at:at + size], structure, strings)
            at += size
        else:
            at += 4


def nodes(tree, at, strings):
    result, path, open_nodes = [], [], []
    while True:
        token, = struct.unpack_from('>I', tree, at)
        at += 4
        if token == 1:
            end = tree.index(b'\0', at)
            path.append(tree[at:end].decode())
            open_nodes.append({})
            result.append(('/'.join(path) or '/', open_nodes[-1]))
            at = (end + 4) & ~3
        elif token == 2:
            path.pop()
            open_nodes.pop()
        elif token == 3:
            length, name = struct.unpack_from('>2I', tree, at)
            name = tree[strings + name:tree.index(b'\0', strings + name)].decode()
            open_nodes[-1][name] = tree[at + 8:at + 8 + length]
            at = (at + 8 + length + 3) & ~3
        elif token == 9:
            return result
        elif token != 4:
            raise ValueError('invalid device tree')


def check_sep_window(image):
    """Refuse an M2 Pro/Max/Ultra tree that hands the SEP to Stage 2 without its DMA window.

    Stage 2 then can't attach to the SEP and never starts Linux (linux#7378).
    """
    for tree in trees(image):
        compatible = set(tree[0][1].get('compatible', b'').rstrip(b'\0').decode().split('\0'))
        if not compatible & T602X:
            continue
        phandles = {properties['phandle']: properties for _, properties in tree if 'phandle' in properties}
        for _, sep in tree:
            if not any(sep.get('aurora,sep-handoff-version', b'')):
                continue
            dart = phandles.get(sep.get('iommus', b'')[:4], {})
            if any(sep.get(name, dart.get(name)) != value for name, value in SEP_WINDOW.items()):
                raise ValueError('a device tree lacks the SEP address window, so the Mac would not start: '
                                 + ', '.join(sorted(compatible)))
