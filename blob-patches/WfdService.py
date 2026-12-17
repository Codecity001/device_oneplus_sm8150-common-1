# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
from struct import pack_into, unpack_from
from zipfile import ZipFile, ZIP_STORED

from extract_utils.tools import build_tools_dir
from extract_utils.utils import file_path_sha1, run_cmd


def blob_fixup(ctx, file, file_path, *, tmp_dir):
    if file_path_sha1(file_path) != file.hash:
        raise ValueError('Unexpected WfdService APK')

    output = Path(tmp_dir, file.basename)
    with ZipFile(file_path) as source, ZipFile(output, 'w') as target:
        for entry in source.infolist():
            # Soong signs the modified package with the platform key.
            if entry.filename.startswith('META-INF/'):
                continue
            data = source.read(entry)
            if entry.filename == 'AndroidManifest.xml':
                # The pinned manifest declares the service class .WfdService
                # as a required native library on line 47. Remove only that
                # element's START_ELEMENT and END_ELEMENT chunks.
                start = 6180
                if (unpack_from('<HHII', data, start) != (0x102, 16, 76, 47)
                        or unpack_from('<HHII', data, start + 76) != (0x103, 16, 24, 47)):
                    raise ValueError('Unexpected WfdService manifest')
                data = bytearray(data[:start] + data[start + 100:])
                pack_into('<I', data, 4, len(data))
            target.writestr(entry, data, compress_type=ZIP_STORED)

    zipalign = str(Path(build_tools_dir, 'zipalign'))
    run_cmd([zipalign, '-f', '4', str(output), file_path])
