"""The voice helper opens microphones whose shared mix format is plain float.

A USB microphone reported a plain WAVEFORMATEX float mix format, which SoundCard's recorder
asserts against, so capture stopped at once (2026-12-06). These checks use a fake
mediafoundation module; the real device was checked on Windows.
"""

from types import SimpleNamespace
import unittest

from windows import v3voice_audio as audio


class FakeFfi:
    NULL = object()

    def new(self, kind):
        if kind == "WAVEFORMATEXTENSIBLE**":
            return [None]
        if kind == "WAVEFORMATEXTENSIBLE*":
            return SimpleNamespace(Format=SimpleNamespace())
        raise AssertionError(kind)


class FakeClient:
    def __init__(self, tag):
        self.tag = tag
        self.initialized = []

    def GetMixFormat(self, this, pointer):
        pointer[0] = [SimpleNamespace(Format=SimpleNamespace(wFormatTag=self.tag))]
        return 0

    def Initialize(self, this, share, flags, duration, period, fmt, session):
        self.initialized.append(dict(share=share, flags=flags, duration=duration, fmt=fmt))
        return 0


def fake_module():
    calls = []

    class Recorder:
        def __init__(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode=False):
            calls.append((samplerate, channels, blocksize, isloopback, exclusive_mode))

        @property
        def deviceperiod(self):
            return (0.01, 0.003)

    freed = []
    module = SimpleNamespace(
        _Recorder=Recorder, _ffi=FakeFfi(),
        _ole32=SimpleNamespace(AUDCLNT_SHAREMODE_SHARED=0, CoTaskMemFree=freed.append),
        _com=SimpleNamespace(check_error=lambda hr: None if hr == 0 else (_ for _ in ()).throw(RuntimeError(hr))),
    )
    return module, calls, freed


def pointer(client):
    return [[SimpleNamespace(lpVtbl=client)]]


class PlainFloat(unittest.TestCase):
    def test_plain_float_mix_opens_with_plain_float(self):
        module, original_calls, freed = fake_module()
        audio.accept_plain_float_mix(module)
        client = FakeClient(0x0003)
        recorder = module._Recorder(pointer(client), 48000, 1, 480, False)
        self.assertEqual(original_calls, [])
        self.assertEqual(len(freed), 1, "the mix format buffer is freed")
        (call,) = client.initialized
        fmt = call["fmt"].Format
        self.assertEqual((fmt.wFormatTag, fmt.nChannels, fmt.nSamplesPerSec, fmt.wBitsPerSample,
                          fmt.nBlockAlign, fmt.nAvgBytesPerSec, fmt.cbSize),
                         (0x0003, 1, 48000, 32, 4, 192000, 0))
        self.assertEqual(call["share"], 0)
        self.assertEqual(call["flags"], 0x00100000 | 0x80000000 | 0x08000000 | 0x00080000)
        self.assertEqual(call["duration"], 100_000)
        self.assertEqual((recorder.samplerate, recorder.channelmap, recorder._idle_start_time), (48000, [0], None))

    def test_loopback_adds_the_loopback_flag(self):
        module, _, _ = fake_module()
        audio.accept_plain_float_mix(module)
        client = FakeClient(0x0003)
        module._Recorder(pointer(client), 48000, 2, None, True)
        (call,) = client.initialized
        self.assertTrue(call["flags"] & 0x00020000)
        self.assertEqual(call["fmt"].Format.nChannels, 2)
        self.assertEqual(call["duration"], int(0.01 * 48000 / 48000 * 10_000_000))

    def test_extensible_and_exclusive_keep_soundcards_own_path(self):
        module, original_calls, freed = fake_module()
        audio.accept_plain_float_mix(module)
        extensible = FakeClient(0xFFFE)
        module._Recorder(pointer(extensible), 48000, 1, 480, False)
        module._Recorder(pointer(FakeClient(0x0003)), 48000, 1, 480, False, True)
        self.assertEqual(original_calls, [(48000, 1, 480, False, False), (48000, 1, 480, False, True)])
        self.assertEqual(extensible.initialized, [])
        self.assertEqual(len(freed), 1, "exclusive mode never asks for the mix format")

    def test_other_formats_are_left_to_soundcard(self):
        module, original_calls, _ = fake_module()
        audio.accept_plain_float_mix(module)
        module._Recorder(pointer(FakeClient(0x0001)), 48000, 1, 480, False)
        self.assertEqual(len(original_calls), 1)

    def test_bad_channel_maps_are_refused(self):
        module, _, _ = fake_module()
        audio.accept_plain_float_mix(module)
        for channels in ([1], [0, 2], 0):
            with self.subTest(channels=channels), self.assertRaises(TypeError):
                module._Recorder(pointer(FakeClient(0x0003)), 48000, channels, 480, False)

    def test_patch_is_installed_once_and_tolerates_missing_module(self):
        module, original_calls, _ = fake_module()
        audio.accept_plain_float_mix(module)
        patched = module._Recorder.__init__
        audio.accept_plain_float_mix(module)
        self.assertIs(module._Recorder.__init__, patched)
        module._Recorder(pointer(FakeClient(0xFFFE)), 48000, 1, 480, False)
        self.assertEqual(len(original_calls), 1, "the original runs once, not wrapped twice")
        audio.accept_plain_float_mix(None)
        audio.accept_plain_float_mix(SimpleNamespace())


if __name__ == "__main__":
    unittest.main()
