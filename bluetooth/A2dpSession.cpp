// SPDX-License-Identifier: Apache-2.0

#include <BluetoothAudioSessionControl.h>

using android::bluetooth::audio::BluetoothAudioSessionControl;
using android::hardware::bluetooth::audio::V2_0::SessionType;

namespace vendor::qti::btoffload::V2_1 {
int audio_stream_open_qti();
}

// The calling offload library owns this flag and only clears the 2.0 flag
// when switching back to the Android session.
extern "C" uint8_t qti_audio_hal_2_1 __attribute__((weak));

extern "C" int oneplus_open_a2dp_session() {
    if (&qti_audio_hal_2_1 != nullptr) {
        qti_audio_hal_2_1 = 0;
        if (BluetoothAudioSessionControl::IsSessionReady(
                    SessionType::A2DP_HARDWARE_OFFLOAD_DATAPATH)) {
            // The caller interprets -1 as "use Android without probing QTI 2.0".
            return -1;
        }
    }
    return vendor::qti::btoffload::V2_1::audio_stream_open_qti();
}
