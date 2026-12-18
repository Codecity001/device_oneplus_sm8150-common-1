#!/usr/bin/env -S PYTHONPATH=../../../tools/extract-utils python3
#
# SPDX-FileCopyrightText: 2024 The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#

import tempfile
from functools import partial
from hashlib import sha256
from os import path
from pathlib import Path
from shutil import copy2
from zipfile import ZipFile

from extract_utils.fixups_blob import (
    blob_fixup,
    blob_fixups_user_type,
)
from extract_utils.fixups_lib import (
    lib_fixups,
    lib_fixups_user_type,
)
from extract_utils.main import (
    ExtractUtils,
    ExtractUtilsModule,
)
from extract_utils.tools import (
    apktool_path,
    build_tools_dir,
    java_path,
)
from extract_utils.utils import file_path_sha1, run_cmd

namespace_imports = [
    'device/oneplus/sm8150-common',
    'hardware/oplus',
    'hardware/qcom-caf/sm8150',
    'hardware/qcom-caf/wlan',
    'vendor/qcom/opensource/commonsys-intf/display',
    'vendor/qcom/opensource/commonsys/display',
    'vendor/qcom/opensource/dataservices',
    'vendor/qcom/opensource/display',
]


def lib_fixup_vendor_suffix(lib: str, partition: str, *args, **kwargs):
    return f'{lib}_{partition}' if partition == 'vendor' else None


lib_fixups: lib_fixups_user_type = {
    **lib_fixups,
    (
        'com.qualcomm.qti.dpm.api@1.0',
        'libmmosal',
        'vendor.qti.hardware.wifidisplaysession@1.0',
        'vendor.qti.imsrtpservice@3.0',
    ): lib_fixup_vendor_suffix,
}


def replace_patched_dex(
    patch: str, ctx, file, file_path: str, *args, tmp_dir: str, **kwargs
):
    # Swap only the reassembled dex and manifest into the original APK:
    # apktool_pack() would drop its v1 signature and the page alignment
    # of its stored native libraries.
    with open(path.join(ctx.module_dir, patch)) as f:
        patched_targets = {
            line[len('+++ b/') :].strip()
            for line in f
            if line.startswith('+++ b/')
        }
    smali_dirs = {
        target.split('/', 1)[0]
        for target in patched_targets
        if target.startswith('smali')
    }
    dex_files = [
        'classes.dex' if d == 'smali' else d.removeprefix('smali_') + '.dex'
        for d in sorted(smali_dirs)
    ]
    has_manifest = any(target == 'AndroidManifest.xml' for target in patched_targets)

    run_cmd([java_path, '-jar', apktool_path, 'b', '--no-apk', tmp_dir])
    built_dir = path.join(tmp_dir, 'build', 'apk')
    zip_args = ['-C', built_dir]
    for dex in dex_files:
        zip_args += ['-f', path.join(built_dir, dex)]
    if has_manifest:
        zip_args += ['-f', path.join(built_dir, 'AndroidManifest.xml')]

    entries = [info.filename for info in ZipFile(file_path).infolist()]
    # zip2zip takes each name as a glob or an in:out mapping.
    assert not any(set(name) & set('*?[]{}\\:') for name in entries)

    soong_zip, merge_zips, zip2zip, zipalign = (
        path.join(build_tools_dir, tool)
        for tool in ('soong_zip', 'merge_zips', 'zip2zip', 'zipalign')
    )
    with tempfile.TemporaryDirectory() as work_dir:
        patch_zip = path.join(work_dir, 'patch.zip')
        merged = path.join(work_dir, 'merged.zip')
        ordered = path.join(work_dir, 'ordered.zip')

        run_cmd([soong_zip, '-o', patch_zip, '-L', '0'] + zip_args)
        run_cmd([merge_zips, '-ignore-duplicates', merged, patch_zip, file_path])
        run_cmd([zip2zip, '-t', '-i', merged, '-o', ordered] + entries)
        run_cmd([zipalign, '-f', '-p', '4', ordered, file_path])


def apktool_patch_dex(patch: str) -> blob_fixup:
    return (
        blob_fixup()
        .apktool_unpack(patch)
        .patch_dir(patch)
        .call(partial(replace_patched_dex, patch))
    )


# ARM64 mod_table_close offsets and SHA-256 before and after the fix.
FASTRPC_CLOSE = {
    'libadsprpc.so': (
        0x30a2c,
        '1892e92b7b90d7935ab35512e0b78b5beb056fee643831320e6f88e730cff8ff',
        '13fdeff58af77050e4e09a9a830455607fb6cce4649109ecb58ea40ecadab81b',
    ),
    'libsdsprpc.so': (
        0x30a48,
        '4beb64ce020633cca4f1b74cf48db4b414592043c5ac3921c16a9a9cbeee9dee',
        '9977e078e11774995605efff7f1f52b4d6b00466471db268eea4b68e15743a96',
    ),
}


def fix_fastrpc_close(ctx, file, file_path: str, *, tmp_dir=None):
    offset, original, fixed = FASTRPC_CLOSE[path.basename(file.dst)]
    target = Path(file_path)
    data = bytearray(target.read_bytes())
    digest = sha256(data).hexdigest()
    if digest == fixed:
        return
    if digest != original:
        raise ValueError(f'Unexpected FastRPC version for {file.dst}')

    # The stock close reports 512 even after dropping a valid reference.
    # Reuse the flags from subs (overflow already checked) to branch to
    # removal on the last reference. Otherwise mark a shared close in x20,
    # whose high half is zero on lookup failure (mov w20, w2).
    data[offset:offset + 12] = bytes.fromhex('288b00b9 6d090054 14008092')
    # After unlocking, branch to success for a shared close. Keep 512 for
    # missing handles and leave the separate dlclose error path intact.
    data[offset + 0x5C:offset + 0x68] = bytes.fromhex('5406f8b7 00408052 17000014')
    data[offset + 0x124:offset + 0x128] = bytes.fromhex('e0031f2a')  # mov w0, wzr
    if sha256(data).hexdigest() != fixed:
        raise ValueError(f'Invalid FastRPC fixup for {file.dst}')
    target.write_bytes(data)


QTI_OPEN = b'_ZN6vendor3qti9btoffload4V2_121audio_stream_open_qtiEv'

blob_fixups: blob_fixups_user_type = {
    'odm/bin/hw/vendor.oplus.hardware.biometrics.fingerprint@2.1-service': blob_fixup()
        .add_needed('libshims_fingerprint.oplus.so'),
    'odm/etc/vintf/manifest/manifest_oplus_fingerprint.xml': blob_fixup()
        .patch_file('blob-patches/manifest_oplus_fingerprint.patch'),
    ('odm/lib/liba2dpoffload.so', 'odm/lib/libaudioEngineerTest.so', 'vendor/lib/libhdmipassthru.so', 'vendor/lib/libssrec.so'): blob_fixup()
        .replace_needed('libaudioroute.so', 'libaudioroute-v34.so'),
    ('odm/lib64/mediadrm/libwvdrmengine.so', 'odm/lib64/libwvhidl.so'): blob_fixup()
        .add_needed('libcrypto_shim.so'),
    'vendor/lib64/libarcsoft_super_night_raw.so': blob_fixup()
        .clear_symbol_version('remote_handle_close')
        .clear_symbol_version('remote_handle_invoke')
        .clear_symbol_version('remote_handle_open')
        .clear_symbol_version('remote_register_buf_attr')
        .clear_symbol_version('remote_register_buf'),
    'product/app/PowerOffAlarm/PowerOffAlarm.apk': blob_fixup()
        .apktool_patch('blob-patches/PowerOffAlarm.patch'),
    'product/etc/sysconfig/com.android.hotwordenrollment.common.util.xml': blob_fixup()
        .regex_replace('/my_product', '/product'),
    'product/priv-app/OnePlusCamera/OnePlusCamera.apk': apktool_patch_dex('blob-patches/OnePlusCamera.patch'),
    'system/framework/WfdCommon.jar': blob_fixup()
        .apktool_patch('blob-patches/WfdCommon.patch'),
    'system_ext/framework/oplus-ims-ext.jar': blob_fixup()
        .apktool_patch('blob-patches/oplus-ims-ext.patch'),
    'system_ext/lib64/libwfdservice.so': blob_fixup()
        .replace_needed('android.media.audio.common.types-V4-cpp.so', 'android.media.audio.common.types-V5-cpp.so'),
    'system_ext/priv-app/WfdService/WfdService.apk': blob_fixup()
        .patch_file('blob-patches/WfdService.py'),
    'vendor/app/IWlanService/IWlanService.apk': blob_fixup()
        .apktool_patch('blob-patches/IWlanService-null-credentials.patch'),
    'vendor/bin/hw/vendor.dolby.hardware.dms@2.0-service': blob_fixup()
        .add_needed('libstagefright_foundation-v33.so'),
    'vendor/etc/faceunlock/resources.zip': blob_fixup()
        .patch_file('blob-patches/OPFaceUnlock.py'),
    'vendor/etc/init/vendor.qti.adsprpc-service.rc': blob_fixup()
        .patch_file('blob-patches/vendor.qti.adsprpc-service.rc.patch'),
    'vendor/etc/init/vendor.qti.cdsprpc-service.rc': blob_fixup()
        .patch_file('blob-patches/vendor.qti.cdsprpc-service.rc.patch'),
    'vendor/etc/init/vendor.sensors.sscrpcd.rc': blob_fixup()
        .regex_replace(r'(?m)^    class early_hal$', '    class hal')
        .patch_file('blob-patches/vendor.sensors.sscrpcd.rc.patch'),
    'vendor/etc/init/vppservice.rc': blob_fixup()
        .patch_file('blob-patches/vppservice.rc.patch'),
    'vendor/etc/sensors/sns_reg_config': blob_fixup()
        .regex_replace('version=8', 'version=9'),
    'vendor/etc/libnfc-nci.conf': blob_fixup()
        .regex_replace('NFC_DEBUG_ENABLED=0x01', 'NFC_DEBUG_ENABLED=0x00'),
    'vendor/etc/libnfc-nxp.conf': blob_fixup()
        .regex_replace('NXP_NFC_DEV_NODE="/dev/pn553"', 'NXP_NFC_DEV_NODE="/dev/nq-nci"')
        .regex_replace('(NXPLOG_.*_LOGLEVEL)=0x03', '\\1=0x02')
        .regex_replace('NFC_DEBUG_ENABLED=0x01', 'NFC_DEBUG_ENABLED=0x00'),
    'vendor/etc/seccomp_policy/wfdhdcphalservice.policy': blob_fixup()
        .add_line_if_missing('gettid: 1'),
    'vendor/etc/wfdconfig.xml': blob_fixup()
        .regex_replace('<AudioStreamInSuspend>0</AudioStreamInSuspend>', '<AudioStreamInSuspend>1</AudioStreamInSuspend>')
        .regex_replace('<HID>0</HID>', '<HID>1</HID>'),
    'vendor/lib/btaudio_offload_if.so': blob_fixup()
        .binary_regex_replace(QTI_OPEN, b'oneplus_open_a2dp_session'.ljust(len(QTI_OPEN), b'\x00'))
        .add_needed('liboneplus_a2dp_session.so'),
    ('vendor/lib64/libadsprpc.so', 'vendor/lib64/libsdsprpc.so'): blob_fixup()
        .call(fix_fastrpc_close, need_tmp_dir=False),
    'vendor/lib64/libdpps.so': blob_fixup()
        .replace_needed('libtinyxml2.so', 'libtinyxml2_1.so')
}  # fmt: skip


# The service and HAL are built together outside the ROM tree.
ST_PREBUILTS = (
    'vendor/bin/hw/android.hardware.audio.service.msmnile',
    'vendor/lib/hw/sound_trigger.primary.msmnile.so',
)


class Sm8150CommonModule(ExtractUtilsModule):
    def parse(self, regenerate, section):
        super().parse(regenerate, section)
        pins = {
            f.dst: f.hash for group in self.proprietary_files
            for f in group.file_list.all_files if f.dst in ST_PREBUILTS
        }
        self.st_prebuilts = []
        for dst in ST_PREBUILTS:
            if not pins.get(dst):
                raise SystemExit(f'Pin {dst} in proprietary-files.txt')
            src = Path(self.vendor_path, 'proprietary', dst)
            if not src.is_file() or file_path_sha1(src) != pins[dst]:
                raise SystemExit(f'Restore the pinned prebuilt at {src}')
            self.st_prebuilts.append(src)

    def cleanup(self, skip_firmware=False):
        with tempfile.TemporaryDirectory() as backup:
            for src in self.st_prebuilts:
                copy2(src, backup)
            try:
                super().cleanup(skip_firmware)
            finally:
                for src in self.st_prebuilts:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    copy2(Path(backup, src.name), src)

    def process_file(self, file, *args, **kwargs):
        if file.dst in ST_PREBUILTS:
            return True
        return super().process_file(file, *args, **kwargs)


module = Sm8150CommonModule(
    'sm8150-common',
    'oneplus',
    blob_fixups=blob_fixups,
    lib_fixups=lib_fixups,
    namespace_imports=namespace_imports,
)


def add_custom_modules(ctx, packages_ctx):
    ctx.bp_out.write(Path(__file__).with_name('proprietary-files.bp.in').read_text())
    ctx.product_mk_out.write(
        '\nPRODUCT_PACKAGES += \\\n'
        '    libaudiohal@6.0 \\\n'
        '    prebuilt_libCameraMDMHelper@2.0\n'
    )


module.proprietary_files[0].add_post_makefile_generation_fn(add_custom_modules)

if __name__ == '__main__':
    utils = ExtractUtils.device(module)
    utils.run()
