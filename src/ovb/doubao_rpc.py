"""Small adapters for Doubao's native keyboard paths.

Doubao ignores the ``LLKHF_INJECTED`` flag on ordinary Win32 synthetic
keyboard events.  The native RPC functions are retained as a narrow diagnostic
adapter, while the production voice path uses an optional Frida callback hook
to clear that flag inside Doubao's own low-level keyboard callback.  It is
deliberately lazy: importing the bridge must still work when Doubao is not
installed or when tests run off Windows.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import struct
import sys
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Tuple

from . import diagnostic_trace, voice_key_physicalizer_windows, voice_program_manager


DEFAULT_PIPE = r"\\.\pipe\ObricIme\oime-server"
_RPC_DLL_NAME = "rpc.dll"
_IME_SERVICE_NAME = "ImeService.exe"
_TSF_CORE_NAME = "tsf-oime-core.dll"
VOICE_PRESS_STOP_MESSAGE = 0x3E9
_DOUBAO_0900_HOOK_LAYOUT = (0x7426C0, 0x7427F1, 0x7427F7, 0x7431CD, 0x38)
_DOUBAO_09122_HOOK_LAYOUT = (0x782D80, 0x782EB2, 0x782EB8, 0x783B7A, 0x38)
_DOUBAO_0927_HOOK_LAYOUT = (0x7829E0, 0x782B12, 0x782B18, 0x7837DA, 0x38)
# 0.9.3.20 has one shared CallNextHookEx exit after native processing.
# Zero decision/stack fields mean no consumed-byte hook; never reuse the old
# callback's stack layout in this rewritten callback.
_DOUBAO_09320_HOOK_LAYOUT = (0x7CD5A0, 0x7CE5B2, 0x7CE5B8, 0, 0)
# 1.0.0.23 keeps 0.9.3.20's shape (one shared CallNextHookEx exit after native
# processing) but the callback was rewritten: .text grew by ~2.4 MB and none of
# the 0.9.3.20 byte signatures survive.  Located by resolving user32.dll's IAT
# slot for CallNextHookEx (0x15C6420) and walking back through every ``FF 15``
# call site, then keeping the one whose .pdata function is a large-stack-frame
# callback: [0x7DDD90, 0x7DF2A7) with 0xB0A bytes of locals.  The other two
# call sites are a 1635-byte cleanup path and a 41-byte forwarding thunk.
_DOUBAO_10023_HOOK_LAYOUT = (0x7DDD90, 0x7DF19D, 0x7DF1A3, 0, 0)
# 1.1.1.12 keeps 1.0.0.23's forward-only shape and its callback prologue is
# byte-for-byte identical; only the whole .text moved (~+0xF480) and the
# CallNextHookEx IAT slot moved to 0x16893E8. Verified statically on the real
# binary (no attach): callback [0x7ED410,0x7EE927) with 0xAB0-byte frame, its
# single FF 15 forward at 0x7EE81D (+0x140D into the callback, same as 1.0.0.23),
# FF 15 rel32 reversing to the IAT slot. The other FF 15 site is the cleanup
# path [0x7EF3C0,0x7EFA4C) which restores rsp then returns.
_DOUBAO_11112_HOOK_LAYOUT = (0x7ED410, 0x7EE81D, 0x7EE823, 0, 0)
# 1.1.1.13 is byte-for-byte the same callback layout as 1.1.1.12: the callback
# [0x7ED410,0x7EE927) still has its single FF 15 forward at 0x7EE81D (+0x140D),
# the IAT slot is still 0x16893E8, and the entry/forward byte signatures match.
# Only the three binary digests changed (silent self-update). Verified statically
# on the real binaries: no attach, no IME launch.
_DOUBAO_11113_HOOK_LAYOUT = (0x7ED410, 0x7EE81D, 0x7EE823, 0, 0)
# 1.1.3.7 rewrote the callbacks again (not a plain .text slide) and, unlike
# earlier builds, registers TWO low-level hooks. Both call CallNextHookEx
# through the same IAT slot 0x18156B0 and have near-identical forward
# sequences, so a "unique FF 15 signature" alone picks the WRONG one:
#   - 0x82137b SetWindowsHookExW(idHook=0xD WH_KEYBOARD_LL, lpfn=0x828870)
#   - 0x828cae SetWindowsHookExW(idHook=0xE WH_MOUSE_LL,   lpfn=0x829710)
# The first v0.2.7 layout used 0x829710 (the MOUSE callback); its forward
# signature carried a unique rel32 and beat the "unique signature" check, but
# injected lctrl/lalt are keyboard events delivered to the KEYBOARD callback,
# so the hook never saw them and the INJECTED flag was never cleared in IME.
# The keyboard callback 0x828870 is proven by its prologue reading
# KBDLLHOOKSTRUCT: `cmp dword [r8], 0x1B` (vkCode) and `test byte [r8+8],0x10`
# (flags & LLKHF_INJECTED). Its single FF 15 forward at 0x828C41 reverses to
# the same CallNextHookEx slot; .pdata function is [0x828870,0x828C70).
# Signature-based inheritance correctly fails closed here, so be explicit.
_DOUBAO_1137_HOOK_LAYOUT = (0x828870, 0x828C41, 0x828C47, 0, 0)
_VERIFIED_IME_SERVICE_BUILDS = {
    "94b17bdca571ac3cd2dafa687b4cb8e3a789cda9d044276483003b0a9e8f77a6":
        _DOUBAO_0900_HOOK_LAYOUT,
    "94ace7e504e6aa70c15095d5219604aee93e17247eb85429a046c7a4fdb95e90":
        _DOUBAO_09122_HOOK_LAYOUT,
    "38742f838d58b6e5b87a08564c6917da1d75ac6b81ec6ee3388ffaaac7c9f3ad":
        _DOUBAO_0927_HOOK_LAYOUT,
    "0352f9b70b33a2cde9632154435611dbea7731c85461457da143a683dae5a646":
        _DOUBAO_09320_HOOK_LAYOUT,
    "fee3566aeb39913707b0afe6afd1c4e0ab84d5c676bf3abe1f9ea265d878cec3":
        _DOUBAO_10023_HOOK_LAYOUT,
    "68a7642e6d590fc7dc1488d446fde3fdd1cc2ceb978951f76a48c24d48f82b06":
        _DOUBAO_11112_HOOK_LAYOUT,
    "18b9ee6f4ace0bbf5d3619c2a8a2c9fa8db8027ba568a6d6960f6a54b2d380b2":
        _DOUBAO_11113_HOOK_LAYOUT,
    "d47bde1bf082d8a67d3a34673bfeeb7f46f8ce25283cc314352d94e9eb8d2813":
        _DOUBAO_1137_HOOK_LAYOUT,
}
# These gates belong to the same exact build as the callback, not just the
# same version label. Both are checked in loaded memory before any hook.
_VERIFIED_HOOK_SIGNATURES = {
    _DOUBAO_0900_HOOK_LAYOUT: (
        bytes.fromhex("FF 15 59 9B 8A 00 E9 FB 09 00 00"),
        bytes.fromhex("80 7C 24 38 00 75 14"),
    ),
    _DOUBAO_09122_HOOK_LAYOUT: (
        bytes.fromhex("FF 15 D0 F4 95 00 E9 E9 0C 00 00"),
        bytes.fromhex("80 7C 24 38 00 75 16"),
    ),
    _DOUBAO_0927_HOOK_LAYOUT: (
        bytes.fromhex("FF 15 40 E8 95 00 E9 E9 0C 00 00"),
        bytes.fromhex("80 7C 24 38 00 75 16"),
    ),
}
# Entry and the single forward call plus its cleanup continuation. These are
# checked before either hook is installed, alongside the exact disk digest.
_VERIFIED_FORWARD_ONLY_SIGNATURES = {
    _DOUBAO_09320_HOOK_LAYOUT: (
        bytes.fromhex("40 55 56 57 41 54 41 55 41 56 41 57 48 8D AC 24 D0 F6 FF FF"),
        bytes.fromhex("FF 15 50 AE B9 00 48 8B D8 48 8D 8D A0 05 00 00 E8 49 9B FF FF 48 8B C3"),
    ),
    _DOUBAO_10023_HOOK_LAYOUT: (
        bytes.fromhex("4C 8B DC 53 56 57 41 54 41 55 41 56 41 57 48 81 EC B0 0A"),
        bytes.fromhex("FF 15 7D 72 DE 00 48 8B D8 48 8D 8C 24 20 07 00 00 E8 1D 88 FF FF"),
    ),
    # 1.1.1.13 shares this exact layout tuple (and therefore these signatures).
    _DOUBAO_11112_HOOK_LAYOUT: (
        bytes.fromhex("4C 8B DC 53 56 57 41 54 41 55 41 56 41 57 48 81 EC B0 0A"),
        bytes.fromhex("FF 15 C5 AB E9 00 48 8B D8 48 8D 8C 24 20 07 00 00 E8 1D 88 FF FF"),
    ),
    # 1.1.3.7: signatures of the KEYBOARD callback 0x828870 (WH_KEYBOARD_LL,
    # verified by cmp [r8],0x1B / test [r8+8],0x10), NOT the mouse callback
    # 0x829710 that v0.2.7 mistakenly used. forward @ 0x828C41 has rel32
    # 0xFECA69 -> IAT slot 0x18156B0 (CallNextHookEx). Entry is unique in .text.
    _DOUBAO_1137_HOOK_LAYOUT: (
        bytes.fromhex("40 55 53 56 57 41 54 41 56 41 57 48 8D AC 24 90 FE FF FF 48"),
        bytes.fromhex("FF 15 69 CA FE 00 48 8B 8D 50 01 00 00 48 33 CC E8 DA 76 DC 00"),
    ),
}
_VERIFIED_VOICE_STOP_BUILDS = {
    "a3ead1a55850257bac01a878c899f42291a1f41bd2b834e0caa5c5b66a674e02": (
        "94b17bdca571ac3cd2dafa687b4cb8e3a789cda9d044276483003b0a9e8f77a6",
        "77d58bfc5bbc9016ee58135967603fbab19a30e79a1c338bce6a2df62ce60a83",
        0,
    ),
    "0be0cb35d864d06b2c8b5267d9f0669a1383493f557a45c6a1ebbfa203e85e53": (
        "94ace7e504e6aa70c15095d5219604aee93e17247eb85429a046c7a4fdb95e90",
        "8544bfb87d8d2cc847b13e2ccc9bbd2220b20bceafdd1fc88ad5eaff5a28bb02",
        # 0.9.1.22's own stop button sends wParam=1. Without it, the
        # service suppresses a stop during the first 800 ms after triggering.
        1,
    ),
    "e3ee88527bf6bd38156e86b93413ca004a829809ad51f064a42db44814e9a5d5": (
        "38742f838d58b6e5b87a08564c6917da1d75ac6b81ec6ee3388ffaaac7c9f3ad",
        "ef827968a374de491529f65eade36d58c7eab78933ebe8508bd2fed8563290c0",
        # 0.9.2.7 retains the native stop button's wParam=1 fast-stop path.
        1,
    ),
    "a3116866686a6c3f2b5d022ff9575ad70849899e5016d519dc5b5eb2b5bbf791": (
        "0352f9b70b33a2cde9632154435611dbea7731c85461457da143a683dae5a646",
        "984b8e80b8221ea0b659a93f5b8a396207f0e846879b135872e12a765de6c39f",
        # Native stop button and RPC handler still use source 1 to bypass
        # the first-800-ms guard; an idle RPC stop cannot start recording.
        1,
    ),
    "de0ab466cd4b667bf6a6ec7710c4f0750c41fb806c7809d52538f1d4d5b07749": (
        "fee3566aeb39913707b0afe6afd1c4e0ab84d5c676bf3abe1f9ea265d878cec3",
        "8fa4b16de76d88d179d8e1133eaa18652a665c51abe086060ce0b88dff0ea67b",
        # 1.0.0.23: same first-800-ms guard as 0.9.3.20, so the native stop
        # button still needs wParam=1.  VERIFY ON DEVICE before relying on it.
        1,
    ),
    "80a93177dfd92672307382d789a834fd5cd8471d1d861957ceaf8cc1aca5d7a2": (
        "68a7642e6d590fc7dc1488d446fde3fdd1cc2ceb978951f76a48c24d48f82b06",
        "6ba1c0537d31ae10b506f7fdc01e00d2e6d3a83dcaebad9c3751142654ea253e",
        # 1.1.1.12 keeps the forward-only callback and the same first-800-ms
        # guard, so the native stop button still needs wParam=1.
        # VERIFY ON DEVICE before relying on it.
        1,
    ),
    "b8c5184e99c0c748329705cba9b884f370eee4cf89238fdfa9573432cd904dec": (
        "18b9ee6f4ace0bbf5d3619c2a8a2c9fa8db8027ba568a6d6960f6a54b2d380b2",
        "1c17c152f8d70d01c217ce63045de9b44b80607ee849a08f11c6af5a72a6c13c",
        # 1.1.1.13 only changed the three digests; the forward-only callback
        # and the first-800-ms stop guard are unchanged from 1.1.1.12.
        # VERIFY ON DEVICE before relying on wParam=1.
        1,
    ),
    "97b233b8cf15617b954d6820acb3594cbde9963d8fb4be1be674b4f26093ba95": (
        "d47bde1bf082d8a67d3a34673bfeeb7f46f8ce25283cc314352d94e9eb8d2813",
        "9bf6cfa08468d9149cb39ee4bd499e50c3b6b1507ad1054f8bf50b190a8dd543",
        # 1.1.3.7 keeps the forward-only callback; the native stop button
        # still needs wParam=1 to bypass the first-800-ms guard. New layout
        # has no sibling build, so signature inheritance cannot supply this.
        # VERIFY ON DEVICE before relying on wParam=1.
        1,
    ),
}
_PHYSICALIZER_READY_TIMEOUT_SECONDS = 2.0
_MARKER_CONFIRM_TIMEOUT_SECONDS = 0.75
_diagnostic_trace: Optional[diagnostic_trace.DiagnosticTrace] = None
_MODIFIER_VKS = frozenset(
    {
        0x10,  # VK_SHIFT
        0x11,  # VK_CONTROL
        0x12,  # VK_MENU
        0x5B,  # VK_LWIN
        0x5C,  # VK_RWIN
        0xA0,  # VK_LSHIFT
        0xA1,  # VK_RSHIFT
        0xA2,  # VK_LCONTROL
        0xA3,  # VK_RCONTROL
        0xA4,  # VK_LMENU
        0xA5,  # VK_RMENU
    }
)


def set_diagnostic_trace(trace: Optional[diagnostic_trace.DiagnosticTrace]) -> None:
    global _diagnostic_trace
    _diagnostic_trace = trace


def _trace(event: str, **fields: object) -> None:
    trace = _diagnostic_trace
    if trace is None:
        return
    try:
        payload = dict(trace.current_context())
        payload.update(fields)
        trace.emit(event, **payload)
    except BaseException:
        pass


def _module_sha256(path: str) -> str:
    """Hash the current module contents at every verification boundary."""

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _pe_sections(data: bytes) -> Optional[list[tuple[str, int, int, int, int]]]:
    """Parse PE section headers with the standard library only.

    Returns ``(name, virtual_address, virtual_size, raw_offset, raw_size)``
    tuples. Importing pefile is deliberately avoided: the user's runtime must
    not gain a new dependency just to recognise a silent IME update.
    """
    try:
        if len(data) < 0x40 or data[:2] != b"MZ":
            return None
        pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
        if pe_offset + 24 > len(data) or data[pe_offset:pe_offset + 4] != b"PE\0\0":
            return None
        coff = pe_offset + 4
        section_count = struct.unpack_from("<H", data, coff + 2)[0]
        optional_size = struct.unpack_from("<H", data, coff + 16)[0]
        section_table = coff + 20 + optional_size
        if section_count == 0 or section_count > 256:
            return None
        sections: list[tuple[str, int, int, int, int]] = []
        for index in range(section_count):
            offset = section_table + index * 40
            if offset + 40 > len(data):
                return None
            name = data[offset:offset + 8].rstrip(b"\0").decode("latin-1")
            virtual_size, virtual_address, raw_size, raw_offset = struct.unpack_from(
                "<IIII", data, offset + 8
            )
            sections.append(
                (name, virtual_address, virtual_size, raw_offset, raw_size)
            )
        return sections
    except (struct.error, IndexError, ValueError, UnicodeDecodeError):
        return None


def _pe_rva_to_offset(
    sections: list[tuple[str, int, int, int, int]], rva: int
) -> Optional[int]:
    for _name, virtual_address, virtual_size, raw_offset, raw_size in sections:
        span = max(virtual_size, raw_size)
        if virtual_address <= rva < virtual_address + span:
            offset = raw_offset + (rva - virtual_address)
            return offset
    return None


def _pe_import_iat_slots(data: bytes, sections: list[tuple[str, int, int, int, int]],
                         image_base: int) -> set[int]:
    """RVAs of imported functions whose name is in ``wanted``."""
    wanted = {"CallNextHookEx"}
    try:
        pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
        coff = pe_offset + 4
        optional_size = struct.unpack_from("<H", data, coff + 16)[0]
        optional = coff + 20
        magic = struct.unpack_from("<H", data, optional)[0]
        # PE32+ has 16 data directories starting at offset 112; PE32 at 96.
        directory_offset = optional + (112 if magic == 0x20B else 96)
        import_rva = struct.unpack_from("<I", data, directory_offset + 8)[0]
        if not import_rva:
            return set()
        descriptor_offset = _pe_rva_to_offset(sections, import_rva)
        if descriptor_offset is None:
            return set()
        slots: set[int] = set()
        for index in range(256):  # bound by IMAGE_IMPORT_DESCRIPTOR count
            entry = descriptor_offset + index * 20
            if entry + 20 > len(data):
                break
            original_thunk, _stamp, _chain, name_rva, first_thunk = struct.unpack_from(
                "<IIIII", data, entry
            )
            if not (original_thunk or first_thunk or name_rva):
                break
            name_offset = _pe_rva_to_offset(sections, name_rva)
            if name_offset is None:
                continue
            end = data.find(b"\0", name_offset)
            if end < 0:
                continue
            dll_name = data[name_offset:end].decode("latin-1").lower()
            if not dll_name.endswith("user32.dll"):
                continue
            lookup_rva = original_thunk or first_thunk
            lookup_offset = _pe_rva_to_offset(sections, lookup_rva)
            thunk_offset = _pe_rva_to_offset(sections, first_thunk)
            if lookup_offset is None or thunk_offset is None:
                continue
            width = 8 if magic == 0x20B else 4
            ordinal_flag = 1 << (width * 8 - 1)
            for slot_index in range(4096):
                lookup = lookup_offset + slot_index * width
                thunk = thunk_offset + slot_index * width
                if lookup + width > len(data) or thunk + width > len(data):
                    break
                value = (
                    struct.unpack_from("<Q", data, lookup)[0]
                    if width == 8
                    else struct.unpack_from("<I", data, lookup)[0]
                )
                if value == 0:
                    break
                if value & ordinal_flag:
                    continue
                hint_offset = _pe_rva_to_offset(sections, value)
                if hint_offset is None or hint_offset + 2 >= len(data):
                    continue
                name_end = data.find(b"\0", hint_offset + 2)
                if name_end < 0:
                    continue
                symbol = data[hint_offset + 2:name_end].decode("latin-1")
                if symbol in wanted:
                    slots.add(first_thunk + slot_index * width)
        return slots
    except (struct.error, IndexError, ValueError, UnicodeDecodeError):
        return set()


def _infer_forward_only_layout(
    path: str,
) -> Optional[tuple[tuple[int, int, int, int, int], bytes, bytes]]:
    """Recognise a known callback template by byte signatures, not by hash.

    Returns ``(layout, entry_signature, forward_signature)`` only when the
    whole template is found exactly once and its ``FF 15`` call resolves to the
    import table's ``CallNextHookEx`` slot. Any ambiguity fails closed. This is
    purely static: no Frida attach, no IME launch.
    """
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    sections = _pe_sections(data)
    if sections is None:
        return None
    text = next((s for s in sections if s[0] == ".text"), None)
    if text is None:
        return None
    _text_name, text_rva, _text_vsize, text_raw, text_raw_size = text
    if text_raw + text_raw_size > len(data):
        return None
    text_bytes = data[text_raw:text_raw + text_raw_size]

    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    coff = pe_offset + 4
    optional = coff + 20
    magic = struct.unpack_from("<H", data, optional)[0]
    image_base = (
        struct.unpack_from("<Q", data, optional + 24)[0]
        if magic == 0x20B
        else struct.unpack_from("<I", data, optional + 28)[0]
    )
    iat_slots = _pe_import_iat_slots(data, sections, image_base)
    if not iat_slots:
        return None

    for template_layout, (entry_sig, forward_sig) in (
        _VERIFIED_FORWARD_ONLY_SIGNATURES.items()
    ):
        # Entry must occur exactly once; more than one means we cannot know
        # which site is the callback and must not guess.
        positions: list[int] = []
        start = 0
        while len(positions) < 2:
            found = text_bytes.find(entry_sig, start)
            if found < 0:
                break
            positions.append(found)
            start = found + 1
        if len(positions) != 1:
            continue
        callback_rva = text_rva + positions[0]
        template_callback, template_forward, template_continue, _, _ = template_layout
        forward_rva = callback_rva + (template_forward - template_callback)
        forward_offset = _pe_rva_to_offset(sections, forward_rva)
        if forward_offset is None or forward_offset + len(forward_sig) > len(data):
            continue

        # The rel32 in `FF 15 rel32` changes with the IAT slot address. Compare
        # the invariant bytes only, then reverse the rel32 independently.
        if forward_sig[:2] != b"\xFF\x15" or data[forward_offset:forward_offset + 2] != b"\xFF\x15":
            continue
        if data[forward_offset + 6:forward_offset + len(forward_sig)] != forward_sig[6:]:
            continue
        rel32 = struct.unpack_from("<i", data, forward_offset + 2)[0]
        slot_rva = forward_rva + 6 + rel32
        if slot_rva not in iat_slots:
            continue

        inferred = (
            callback_rva,
            forward_rva,
            forward_rva + 6,
            0,
            0,
        )
        # A shifted template is only acceptable if the forward continuation
        # still sits at the same offset from the callback entry.
        if inferred[2] - inferred[0] != template_continue - template_callback:
            continue
        return inferred, entry_sig, forward_sig
    return None


def _shortcut_vks_to_suppress(vk_codes: Sequence[int]) -> tuple[int, ...]:
    """Return only the final printable/function key that may leak to the app."""

    if len(vk_codes) <= 1:
        return ()
    candidate = int(vk_codes[-1])
    if candidate in _MODIFIER_VKS:
        return ()
    return (candidate,)


def _physicalizer_source(
    vk_codes: Sequence[int],
    callback_rva: int,
    early_forward_rva: int,
    early_continue_rva: int,
    decision_gate_rva: int,
    consumed_stack_offset: int,
) -> str:
    layout = (
        callback_rva, early_forward_rva, early_continue_rva,
        decision_gate_rva, consumed_stack_offset,
    )
    forward_only = layout in _VERIFIED_FORWARD_ONLY_SIGNATURES
    signatures = (_VERIFIED_FORWARD_ONLY_SIGNATURES.get(layout) if forward_only
                  else _VERIFIED_HOOK_SIGNATURES.get(layout))
    if signatures is None:
        raise DoubaoRpcUnavailableError("Doubao hook signatures are not verified")
    first_bytes, second_bytes = (
        ", ".join(f"0x{byte:02X}" for byte in signature)
        for signature in signatures
    )
    if forward_only:
        gate_declarations = """
const nextHook = Process.getModuleByName('user32.dll').getExportByName('CallNextHookEx');
const forwardSlot = earlyForward.add(6).add(earlyForward.add(2).readS32());
"""
        gate_check = (f"!hasBytes(callback, [{first_bytes}]) ||\n"
                      f"    !hasBytes(earlyForward, [{second_bytes}]) ||\n"
                      "    !forwardSlot.readPointer().equals(nextHook)")
        decision_hook = ""
        forward_hook = """
const nextHookTypes = ['pointer', 'int', 'uint64', 'pointer'];
const originalNextHook = new NativeFunction(nextHook, 'int64', nextHookTypes);
Interceptor.replace(nextHook, new NativeCallback(function(hook, code, message, event) {
  const frame = currentFrame();
  if (this.returnAddress.equals(earlyContinue) && code >= 0 &&
      frame !== null && frame.payload !== null &&
      event.equals(frame.event) && message.toNumber() === frame.payload.message &&
      suppressVks.has(frame.payload.vk)) {
    frame.payload.callback_suppressed = true;
    frame.payload.callback_path = 'native_forward';
    return 1;
  }
  return originalNextHook(hook, code, message, event);
}, 'int64', nextHookTypes));
"""
    else:
        gate_declarations = (
            f"const decisionGate = module.base.add(0x{int(decision_gate_rva):X});\n"
            f"const consumedStackOffset = 0x{int(consumed_stack_offset):X};"
        )
        gate_check = (f"!hasBytes(earlyForward, [{first_bytes}]) ||\n"
                      f"    !hasBytes(decisionGate, [{second_bytes}])")
        decision_hook = """
Interceptor.attach(decisionGate, {
  onEnter(args) {
    const frame = currentFrame();
    if (frame === null || frame.payload === null ||
        !suppressVks.has(frame.payload.vk)) return;
    const consumed = this.context.rsp.add(consumedStackOffset);
    frame.payload.original_consumed = consumed.readU8() !== 0;
    consumed.writeU8(1);
    frame.payload.callback_suppressed = true;
    frame.payload.callback_path = 'normal_decision';
  }
});
"""
        forward_hook = """
Interceptor.attach(earlyForward, {
  onEnter(args) {
    const frame = currentFrame();
    if (frame === null || frame.payload === null ||
        !suppressVks.has(frame.payload.vk)) return;
    this.context.rax = ptr(1);
    this.context.pc = earlyContinue;
    frame.payload.callback_suppressed = true;
    frame.payload.callback_path = 'early_bypass';
  }
});
"""
    allowed_vks = ", ".join(f"0x{int(vk):02X}" for vk in vk_codes)
    # The final non-modifier edge is the only part that can leak printable
    # text into the foreground application. Doubao's verified callback sees it
    # first, then a verified forward gate marks it consumed. The forward-only
    # route replaces forwarding only from the verified call site and owned
    # event. Native cleanup runs normally; every other caller is passed through.
    suppressed_vks = ", ".join(
        f"0x{int(vk):02X}"
        for vk in _shortcut_vks_to_suppress(vk_codes)
    )
    marker_prefix = voice_key_physicalizer_windows.VOICE_EVENT_MARKER_PREFIX
    marker_mask = voice_key_physicalizer_windows.VOICE_EVENT_MARKER_PREFIX_MASK
    sequence_mask = voice_key_physicalizer_windows.VOICE_EVENT_MARKER_SEQUENCE_MASK
    return f"""
const module = Process.getModuleByName('ImeService.exe');
const callback = module.base.add(0x{int(callback_rva):X});
const earlyForward = module.base.add(0x{int(early_forward_rva):X});
const earlyContinue = module.base.add(0x{int(early_continue_rva):X});
{gate_declarations}
const allowedVks = new Set([{allowed_vks}]);
const suppressVks = new Set([{suppressed_vks}]);
const pendingByThread = new Map();
const markerPrefix = uint64('0x{marker_prefix:X}');
const markerMask = uint64('0x{marker_mask:X}');
const sequenceMask = uint64('0x{sequence_mask:X}');
function hasBytes(address, expected) {{
  const actual = new Uint8Array(address.readByteArray(expected.length));
  if (actual.length !== expected.length) return false;
  for (let index = 0; index < expected.length; index++) {{
    if (actual[index] !== expected[index]) return false;
  }}
  return true;
}}
if ({gate_check}) {{
  throw new Error('verified Doubao hook layout changed');
}}
function currentFrame() {{
  const stack = pendingByThread.get(Process.getCurrentThreadId());
  if (stack === undefined || stack.length === 0) return null;
  return stack[stack.length - 1];
}}
Interceptor.attach(callback, {{
  onEnter(args) {{
    const threadId = Process.getCurrentThreadId();
    let stack = pendingByThread.get(threadId);
    if (stack === undefined) {{
      stack = [];
      pendingByThread.set(threadId, stack);
    }}
    const frame = {{ payload: null, event: null }};
    stack.push(frame);
    this.remoteMicFrame = frame;
    this.remoteMicThread = threadId;
    if (args[0].toInt32() < 0) return;
    const event = args[2];
    const vk = event.readU32();
    const flags = event.add(8).readU32();
    if (!allowedVks.has(vk) || (flags & 0x10) === 0) return;
    const marker = event.add(16).readU64();
    if (marker.and(markerMask).compare(markerPrefix) !== 0) return;
    if (marker.and(sequenceMask).compare(uint64(0)) === 0) return;
    event.add(8).writeU32(flags & ~0x12);
    event.add(16).writeU64(0);
    const payload = {{
      type: 'marker_processed',
      marker: marker.toString(),
      vk: vk,
      message: args[1].toInt32(),
      key_up: (flags & 0x80) !== 0,
      flags_before: flags,
      flags_after: event.add(8).readU32(),
      extra_before_nonzero: true,
      extra_after_zero: event.add(16).readU64().compare(uint64(0)) === 0,
      callback_suppressed: false,
      callback_path: 'native'
    }};
    frame.payload = payload;
    frame.event = event;
  }},
  onLeave(retval) {{
    const frame = this.remoteMicFrame;
    if (frame === undefined) return;
    const stack = pendingByThread.get(this.remoteMicThread);
    if (stack !== undefined) {{
      const index = stack.lastIndexOf(frame);
      if (index >= 0) stack.splice(index, 1);
      if (stack.length === 0) pendingByThread.delete(this.remoteMicThread);
    }}
    if (frame.payload !== null) send(frame.payload);
  }}
}});
{forward_hook}
{decision_hook}
send({{type: 'ready', callback: callback.toString(),
      early_forward: earlyForward.toString(),
      decision_gate: {"null" if forward_only else "decisionGate.toString()"}}});
"""


class DoubaoRpcError(OSError):
    """Base class for failures talking to Doubao's native RPC client."""


class DoubaoRpcUnavailableError(DoubaoRpcError):
    """Doubao is not installed or its RPC exports are unavailable."""


class DoubaoRpcCallError(DoubaoRpcError):
    """The RPC call was made but Doubao rejected it."""


RpcFunction = Callable[..., int]


class DoubaoPhysicalizer:
    """Clear the injected marker only inside the verified Doubao callback."""

    def __init__(self, log: Optional[Callable[[int, str, tuple[Any, ...]], None]] = None) -> None:
        self._lock = threading.RLock()
        self._session = None
        self._script = None
        self._frida = None
        self._frida_manager = None
        self._target_pid: Optional[int] = None
        self._vk_codes: tuple[int, ...] = ()
        self._status = "not_started"
        self._error: Optional[str] = None
        self._generation = 0
        self._expectation_sequence = 0
        self._marker_expectations: dict[int, dict[str, Any]] = {}
        self._log = log

    @property
    def status(self) -> str:
        with self._lock:
            self._refresh_detached_locked()
            return self._status

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def target_pid(self) -> Optional[int]:
        with self._lock:
            self._refresh_detached_locked()
            return self._target_pid

    @property
    def error(self) -> Optional[str]:
        with self._lock:
            return self._error

    def _refresh_detached_locked(self) -> None:
        if self._status != "active" or self._session is None:
            return
        detached = getattr(self._session, "is_detached", False)
        if not (isinstance(detached, bool) and detached):
            return
        # Frida releases every script with the detached session.  Forget only
        # the current generation; a stale session can never invalidate a later
        # successful attach.
        self._session = None
        self._script = None
        self._frida = None
        manager, self._frida_manager = self._frida_manager, None
        if manager is not None:
            try:
                manager._impl.close()
            except Exception:
                self._frida_manager = manager
                self._status = "cleanup_required"
                self._error = "Frida manager close failed"
                return
        self._target_pid = None
        self._vk_codes = ()
        self._status = "detached"
        self._error = "session_detached"
        _trace(
            "doubao_physicalizer_status",
            status="detached",
            success=False,
            error_type="session_detached",
            generation=int(self._generation),
        )

    def is_active_generation(self, generation: int) -> bool:
        with self._lock:
            self._refresh_detached_locked()
            return (
                self._status == "active"
                and self._session is not None
                and self._script is not None
                and self._generation == int(generation)
            )

    def _set_failure(self, status: str, error: BaseException | str) -> bool:
        self._status = status
        # Frida/native exception messages may embed a process path, PID, or
        # address. Persistent logs consume this field, so only fixed strings
        # or an exception type may cross this boundary.
        self._error = error if isinstance(error, str) else type(error).__name__
        _trace(
            "doubao_physicalizer_status",
            status=str(status),
            success=False,
            error_type=(error if isinstance(error, str) else type(error).__name__),
        )
        return False

    @staticmethod
    def _module_probe_source() -> str:
        return (
            "const module = Process.getModuleByName('ImeService.exe');"
            "send({type: 'module', path: module.path, size: module.size});"
        )

    @staticmethod
    def _verified_callback_rva(path: str) -> Optional[int]:
        layout = DoubaoPhysicalizer._verified_hook_layout(path)
        return int(layout[0]) if layout is not None else None

    @staticmethod
    def _verified_hook_layout(path: str) -> Optional[tuple[int, int, int, int, int]]:
        try:
            module_path = Path(path)
            if module_path.name.casefold() != _IME_SERVICE_NAME.casefold():
                return None
            if "doubaoime" not in str(module_path.parent).casefold():
                return None
            digest = _module_sha256(str(module_path))
        except OSError:
            return None
        layout = _VERIFIED_IME_SERVICE_BUILDS.get(digest)
        source = "hash"
        if layout is None:
            inferred = _infer_forward_only_layout(str(module_path))
            if inferred is not None:
                layout, entry_sig, forward_sig = inferred
                # Register only after all static gates passed, so the Frida
                # script's hasBytes + IAT checks still run against this exact
                # binary. Other builds in the process are unaffected.
                _VERIFIED_IME_SERVICE_BUILDS[digest] = layout
                _VERIFIED_FORWARD_ONLY_SIGNATURES.setdefault(
                    layout, (entry_sig, forward_sig)
                )
                source = "signature"
        _trace(
            "doubao_module_verification",
            module_name=module_path.name,
            sha256=digest,
            verified=layout is not None,
            source=source,
            callback_rva=int(layout[0]) if layout is not None else -1,
            early_forward_rva=int(layout[1]) if layout is not None else -1,
            decision_gate_rva=int(layout[3]) if layout is not None and layout[3] else -1,
        )
        return layout

    @staticmethod
    def _verify_module(path: str) -> bool:
        return DoubaoPhysicalizer._verified_callback_rva(path) is not None

    def _probe_module(self, session: Any) -> Optional[str]:
        info: dict[str, Any] = {}
        ready = threading.Event()

        def on_message(message: dict[str, Any], _data: Any) -> None:
            if message.get("type") == "send":
                payload = message.get("payload") or {}
                if payload.get("type") == "module":
                    info.update(payload)
                    ready.set()
            elif message.get("type") == "error":
                ready.set()

        probe = session.create_script(self._module_probe_source())
        probe.on("message", on_message)
        unloaded = False
        try:
            probe.load()
            if not ready.wait(2.0):
                _trace(
                    "doubao_module_probe",
                    success=False,
                    reason="timeout",
                )
                return None
            path = info.get("path")
            _trace(
                "doubao_module_probe",
                success=bool(path),
                module_name=_IME_SERVICE_NAME,
                module_size=int(info.get("size") or 0),
            )
            return str(path) if path else None
        finally:
            try:
                probe.unload()
                unloaded = True
            finally:
                _trace("doubao_probe_cleanup", script_unloaded=unloaded)

    def _emit_confirmation_log(self, level: int, message: str, *args: Any) -> None:
        """Optional normal-log sink, injectable so a missing Doubao install
        never requires importing the logging stack.

        NOTE: marker expectations are NOT a hook-health signal and are no
        longer emitted here. The marker is produced only by rewrite #2 (inside
        ImeService.exe), which deliberately returns early for keys already
        cleaned by rewrite #1 in our own process -- the normal case. A timeout
        therefore says nothing about whether the keyboard hook saw the key.
        Diagnostics go to ``_trace`` only; OMET (vk=0xFC, extra=0x4F4D4554) is
        the signal that actually tells whether Doubao responded to the hotkey.
        """
        log = self._log
        if log is None:
            try:
                from . import logging_setup  # noqa: F401 - registers the ovb logger
                import logging

                log = logging.getLogger("ovb").log
            except Exception:
                return
        try:
            log(level, message, *args)
        except Exception:
            pass

    def _finish_marker_expectation(self, token: int, result: str) -> None:
        with self._lock:
            expectation = self._marker_expectations.pop(int(token), None)
            if expectation is None:
                return
            timer = expectation.get("timer")
            if result != "timeout" and timer is not None:
                timer.cancel()
        received = int(expectation["received"])
        expected = int(expectation["expected"])
        phase = str(expectation["phase"])
        # Marker expectations used to be surfaced on the normal log as:
        #   confirmed -> INFO "Doubao hook acknowledged injected voice keys"
        #   timeout   -> WARNING "Doubao hook did NOT acknowledge ... voice
        #                panel may not open after a Doubao update"
        # Both were removed: a timeout is the EXPECTED case (rewrite #1 in our
        # own process already cleared INJECTED, so the in-process fallback #2
        # never emits a marker), so the WARNING fired on every healthy press
        # and misled triage into thinking the hook had failed. Keep it in
        # trace only; see references/注入键观测与排障.md.
        _trace(
            "doubao_marker_expectation",
            phase=phase,
            expected=expected,
            received=received,
            result=str(result),
            **dict(expectation.get("context") or {}),
        )

    def expect_markers(self, phase: str, count: int) -> Optional[int]:
        """Observe target callback delivery without delaying the hotkey path."""

        expected = 0
        try:
            expected = max(0, int(count))
            if expected == 0:
                return None
            with self._lock:
                if self._status != "active" or self._script is None:
                    _trace(
                        "doubao_marker_expectation",
                        phase=str(phase),
                        expected=expected,
                        received=0,
                        result="unavailable",
                    )
                    return None
                self._expectation_sequence += 1
                token = self._expectation_sequence
                context = (
                    dict(_diagnostic_trace.current_context())
                    if _diagnostic_trace is not None
                    else {}
                )
                timer = threading.Timer(
                    _MARKER_CONFIRM_TIMEOUT_SECONDS,
                    self._finish_marker_expectation,
                    args=(token, "timeout"),
                )
                timer.daemon = True
                self._marker_expectations[token] = {
                    "phase": str(phase),
                    "expected": expected,
                    "received": 0,
                    "context": context,
                    "timer": timer,
                }
            _trace(
                "doubao_marker_expectation",
                phase=str(phase),
                expected=expected,
                received=0,
                result="started",
                **context,
            )
            timer.start()
            return token
        except BaseException as exc:
            with self._lock:
                if "token" in locals():
                    self._marker_expectations.pop(token, None)
            _trace(
                "doubao_marker_expectation",
                phase=str(phase),
                expected=expected,
                received=0,
                result="observer_failed",
                error_type=type(exc).__name__,
            )
            return None

    def _on_marker_processed(self, payload: dict[str, Any]) -> None:
        key_up = bool(payload.get("key_up", False))
        phase = "up" if key_up else "down"
        completed: list[int] = []
        marker_context: dict[str, object] = {}
        with self._lock:
            for token, expectation in self._marker_expectations.items():
                if expectation["phase"] != phase:
                    continue
                marker_context.update(expectation.get("context") or {})
                expectation["received"] = int(expectation["received"]) + 1
                if int(expectation["received"]) >= int(expectation["expected"]):
                    completed.append(token)
                break
        _trace(
            "doubao_marker_processed",
            marker=str(payload.get("marker") or ""),
            vk=int(payload.get("vk") or 0),
            message=int(payload.get("message") or 0),
            key_up=key_up,
            flags_before=int(payload.get("flags_before") or 0),
            flags_after=int(payload.get("flags_after") or 0),
            extra_before_nonzero=bool(payload.get("extra_before_nonzero", False)),
            extra_after_zero=bool(payload.get("extra_after_zero", False)),
            callback_suppressed=bool(payload.get("callback_suppressed", False)),
            callback_path=str(payload.get("callback_path") or "unknown"),
            original_consumed=bool(payload.get("original_consumed", False)),
            **marker_context,
        )
        for token in completed:
            self._finish_marker_expectation(token, "confirmed")

    @staticmethod
    def _normalize_vk_codes(vk_codes: Sequence[int]) -> tuple[int, ...]:
        return tuple(dict.fromkeys(int(vk) for vk in vk_codes if 0 < int(vk) <= 0xFF))

    def start(self, vk_codes: Sequence[int]) -> bool:
        with self._lock:
            normalized_vks = self._normalize_vk_codes(vk_codes)
            _trace(
                "doubao_physicalizer_start",
                phase="requested",
                vk_codes=list(normalized_vks),
            )
            if not normalized_vks:
                return self._set_failure("invalid_hotkey", "Doubao hotkey has no valid keys")
            if (
                self._status == "active"
                and self._script is not None
                and self._session is not None
            ):
                detached = getattr(self._session, "is_detached", False)
                if not (isinstance(detached, bool) and detached):
                    if self._vk_codes == normalized_vks:
                        return True
                    try:
                        self._stop_locked()
                    except RuntimeError:
                        return False
                else:
                    self._session = None
                    self._script = None
                    self._frida = None
                    manager, self._frida_manager = self._frida_manager, None
                    if manager is not None:
                        try:
                            manager._impl.close()
                        except Exception:
                            self._frida_manager = manager
                            return self._set_failure(
                                "cleanup_required", "Frida manager close failed"
                            )
                    self._target_pid = None
                    self._vk_codes = ()
                    self._status = "starting"
            if (self._script is not None or self._session is not None
                    or self._frida_manager is not None):
                return self._set_failure(
                    "cleanup_required",
                    "retained Frida resources require stop() before restart",
                )
            self._status = "starting"
            self._error = None

            if sys.platform != "win32":
                return self._set_failure("unavailable", "Doubao physicalizer is Windows-only")
            try:
                import frida  # type: ignore[import-not-found]
            except ImportError as exc:
                return self._set_failure("unavailable", "Python frida package is not installed")

            try:
                # Frida's process list can omit a running ImeService.exe. Reuse
                # Windows discovery; every PID still passes the loaded-module
                # path and build-hash checks below before a hook is installed.
                processes = voice_program_manager._iter_windows_processes()
                candidates = [
                    process
                    for process in processes
                    if str(process.name).casefold() == _IME_SERVICE_NAME.casefold()
                ]
                _trace(
                    "doubao_process_candidates",
                    discovery="windows_toolhelp32",
                    count=len(candidates),
                    pids=[int(process.pid) for process in candidates],
                )
                if not candidates:
                    return self._set_failure("unavailable", "ImeService.exe is not running")
                last_error: Optional[Exception] = None
                for process in candidates:
                    session = None
                    script = None
                    fresh_manager = None
                    try:
                        _trace(
                            "doubao_attach",
                            phase="started",
                            pid=int(process.pid),
                        )
                        try:
                            session = frida.attach(process.pid)
                        except Exception as attach_error:
                            if type(attach_error).__name__ not in {
                                "TransportError", "InvalidArgumentError"
                            }:
                                raise
                            # A failed attach can leave Frida's process-wide
                            # device manager unusable after a profile switch.
                            # A separate manager is owned until this session
                            # has been detached; never retry another failure.
                            _trace(
                                "doubao_attach_recovery",
                                phase="started",
                                error_type=type(attach_error).__name__,
                            )
                            fresh_manager = frida.core.DeviceManager(
                                frida._frida.DeviceManager()
                            )
                            session = fresh_manager.get_local_device().attach(
                                process.pid
                            )
                        _trace(
                            "doubao_attach",
                            phase="finished",
                            pid=int(process.pid),
                            success=True,
                        )
                        module_path = self._probe_module(session)
                        hook_layout = (
                            self._verified_hook_layout(module_path)
                            if module_path
                            else None
                        )
                        if hook_layout is None:
                            raise DoubaoRpcUnavailableError(
                                "ImeService.exe version is not verified"
                            )
                        (
                            callback_rva,
                            early_forward_rva,
                            early_continue_rva,
                            decision_gate_rva,
                            consumed_stack_offset,
                        ) = hook_layout
                        ready = threading.Event()
                        script_error = []

                        def on_message(message: dict[str, Any], _data: Any) -> None:
                            if message.get("type") == "send":
                                payload = message.get("payload") or {}
                                if payload.get("type") == "ready":
                                    ready.set()
                                elif payload.get("type") == "marker_processed":
                                    self._on_marker_processed(payload)
                            elif message.get("type") == "error":
                                script_error.append("script_error")
                                _trace(
                                    "doubao_hook_message",
                                    message_type="error",
                                    error_type="script_error",
                                )
                                ready.set()

                        script = session.create_script(
                            _physicalizer_source(
                                normalized_vks,
                                callback_rva,
                                early_forward_rva,
                                early_continue_rva,
                                decision_gate_rva,
                                consumed_stack_offset,
                            )
                        )
                        script.on("message", on_message)
                        script.load()
                        _trace(
                            "doubao_hook_load",
                            phase="loaded",
                            pid=int(process.pid),
                        )
                        if not ready.wait(_PHYSICALIZER_READY_TIMEOUT_SECONDS):
                            _trace(
                                "doubao_hook_ready",
                                success=False,
                                reason="timeout",
                                timeout_ms=int(
                                    _PHYSICALIZER_READY_TIMEOUT_SECONDS * 1000
                                ),
                            )
                            raise TimeoutError("Doubao callback hook did not report ready")
                        if script_error:
                            raise RuntimeError("Doubao callback hook failed to load")
                        self._frida = frida
                        self._frida_manager = fresh_manager
                        self._session = session
                        self._script = script
                        self._target_pid = int(process.pid)
                        self._vk_codes = normalized_vks
                        self._generation += 1
                        self._status = "active"
                        _trace(
                            "doubao_hook_ready",
                            success=True,
                            pid=int(process.pid),
                            callback_rva=int(callback_rva),
                            early_forward_rva=int(early_forward_rva),
                            decision_gate_rva=int(decision_gate_rva),
                        )
                        return True
                    except BaseException as exc:  # noqa: BLE001 - optional integration
                        _trace(
                            "doubao_attach",
                            phase="failed",
                            pid=int(process.pid),
                            success=False,
                            error_type=type(exc).__name__,
                        )
                        script_unload_failed = False
                        if script is not None:
                            try:
                                script.unload()
                            except Exception:
                                script_unload_failed = True
                        session_detach_failed = False
                        if session is not None:
                            try:
                                session.detach()
                            except Exception:
                                self._session = session
                                session_detach_failed = True
                            else:
                                # A detached Frida session no longer owns any
                                # of its scripts, even if a prior explicit
                                # script.unload() call reported an error.
                                script_unload_failed = False
                        if script_unload_failed:
                            self._script = script
                        cleanup_failed = script_unload_failed or session_detach_failed
                        if fresh_manager is not None:
                            if cleanup_failed:
                                self._frida_manager = fresh_manager
                            else:
                                try:
                                    fresh_manager._impl.close()
                                except Exception:
                                    self._frida_manager = fresh_manager
                                    cleanup_failed = True
                        _trace(
                            "doubao_start_cleanup",
                            pid=int(process.pid),
                            script_unloaded=not script_unload_failed,
                            session_detached=not session_detach_failed,
                            success=not cleanup_failed,
                        )
                        if cleanup_failed:
                            self._frida = frida
                            if not isinstance(exc, Exception):
                                raise
                            return self._set_failure(
                                "cleanup_required",
                                "failed Frida startup resources remain owned",
                            )
                        if not isinstance(exc, Exception):
                            raise
                        last_error = exc
                status = (
                    "unsupported_version"
                    if isinstance(last_error, DoubaoRpcUnavailableError)
                    else "unavailable"
                )
                return self._set_failure(
                    status,
                    last_error or "could not attach to ImeService.exe",
                )
            except Exception as exc:  # noqa: BLE001 - optional integration
                return self._set_failure("unavailable", exc)

    def _stop_locked(self) -> None:
        for expectation in self._marker_expectations.values():
            timer = expectation.get("timer")
            if timer is not None:
                timer.cancel()
        cancelled_expectations = list(self._marker_expectations)
        self._marker_expectations.clear()
        script, session = self._script, self._session
        failures = []
        script_unload_failed = False
        if script is not None:
            try:
                script.unload()
            except Exception:
                script_unload_failed = True
            else:
                self._script = None
        if session is not None:
            try:
                session.detach()
            except Exception:
                failures.append("session detach failed")
            else:
                self._session = None
                self._script = None
                script_unload_failed = False
        if script_unload_failed:
            failures.append("script unload failed")
        if self._session is None and self._frida_manager is not None:
            try:
                self._frida_manager._impl.close()
            except Exception:
                failures.append("Frida manager close failed")
            else:
                self._frida_manager = None
        if failures:
            self._status = "cleanup_required"
            self._error = "; ".join(failures)
            _trace(
                "doubao_physicalizer_stop",
                success=False,
                script_unloaded=not script_unload_failed,
                session_detached=self._session is None,
                cancelled_expectations=len(cancelled_expectations),
            )
            raise RuntimeError("Doubao physicalizer cleanup incomplete")
        self._frida = None
        self._vk_codes = ()
        self._target_pid = None
        self._status = "stopped"
        self._error = None
        _trace(
            "doubao_physicalizer_stop",
            success=True,
            script_unloaded=True,
            session_detached=True,
            cancelled_expectations=len(cancelled_expectations),
        )

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


_physicalizer = DoubaoPhysicalizer()










def _candidate_dll_paths() -> Tuple[str, ...]:
    roots = []
    for variable in ("ProgramFiles", "ProgramW6432"):
        root = os.environ.get(variable)
        if root:
            roots.append(Path(root) / "DoubaoIME")
    roots.append(Path(r"C:\Program Files") / "DoubaoIME")

    paths = []
    for root in dict.fromkeys(roots):
        paths.append(str(root / _RPC_DLL_NAME))
        versions = root / "versions"
        try:
            version_directories = [item for item in versions.iterdir() if item.is_dir()]
        except OSError:
            continue

        def version_key(path: Path) -> tuple[int, ...]:
            try:
                return tuple(
                    int(part)
                    for part in path.name.removeprefix("v").split(".")
                )
            except ValueError:
                return ()

        for version in sorted(version_directories, key=version_key, reverse=True):
            paths.append(str(version / _RPC_DLL_NAME))
    return tuple(dict.fromkeys(paths))


def _resolve_rpc_dll_path() -> str:
    dll_path = next(
        (path for path in _candidate_dll_paths() if os.path.isfile(path)),
        None,
    )
    if dll_path is None:
        raise DoubaoRpcUnavailableError("Doubao rpc.dll was not found")
    return dll_path


def _verified_voice_stop_layout(dll_path: str) -> Optional[tuple[str, str, int]]:
    try:
        path = Path(dll_path)
        if (
            path.name.casefold() != _RPC_DLL_NAME.casefold()
            or "doubaoime" not in str(path.parent).casefold()
        ):
            return None
        rpc_digest = _module_sha256(str(path))
        expected = _VERIFIED_VOICE_STOP_BUILDS.get(rpc_digest)
        source = "hash"
        if expected is None:
            # Silent IME updates change all three digests at once. Accept a
            # new rpc.dll only when its sibling ImeService.exe resolves to an
            # already-verified callback template (hash or static signature),
            # and inherit the stop wParam from a known build of that same
            # layout. A forged rpc.dll with an unverified service is rejected.
            service = path.with_name(_IME_SERVICE_NAME)
            service_layout = DoubaoPhysicalizer._verified_hook_layout(str(service))
            if service_layout is None:
                return None
            inherited_wparam: Optional[int] = None
            for known_rpc_hash, known in _VERIFIED_VOICE_STOP_BUILDS.items():
                if (
                    _VERIFIED_IME_SERVICE_BUILDS.get(known[0]) == service_layout
                    and known_rpc_hash != rpc_digest
                ):
                    inherited_wparam = int(known[2])
                    break
            if inherited_wparam is None:
                return None
            try:
                service_hash = _module_sha256(str(service))
                tsf_hash = _module_sha256(str(path.with_name(_TSF_CORE_NAME)))
            except OSError:
                return None
            expected = (service_hash, tsf_hash, inherited_wparam)
            _VERIFIED_VOICE_STOP_BUILDS[rpc_digest] = expected
            source = "signature"
        service_hash, tsf_hash, _stop_wparam = expected
        if (
            _module_sha256(str(path.with_name(_IME_SERVICE_NAME))) == service_hash
            and _module_sha256(str(path.with_name(_TSF_CORE_NAME))) == tsf_hash
        ):
            return expected
        return None
    except OSError:
        return None


def _verified_voice_stop_build(dll_path: str) -> bool:
    return _verified_voice_stop_layout(dll_path) is not None


def _configure_function(
    library: Any,
    name: str,
    argtypes: Tuple[Any, ...],
) -> RpcFunction:
    try:
        function = getattr(library, name)
    except AttributeError as exc:
        raise DoubaoRpcUnavailableError(f"Doubao rpc.dll is missing {name}") from exc
    function.argtypes = argtypes
    function.restype = ctypes.c_int32
    return function


@lru_cache(maxsize=1)
def _load_api() -> Tuple[RpcFunction, RpcFunction]:
    if sys.platform != "win32":
        raise DoubaoRpcUnavailableError("Doubao RPC is Windows-only")

    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise DoubaoRpcUnavailableError("ctypes.WinDLL is unavailable")

    dll_path = _resolve_rpc_dll_path()
    try:
        library = loader(dll_path)
    except OSError as exc:
        raise DoubaoRpcUnavailableError(f"could not load Doubao rpc.dll: {exc}") from exc

    key_down = _configure_function(
        library,
        "RpcPipe_KeyDown",
        (ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint64, ctypes.c_char_p),
    )
    key_up = _configure_function(
        library,
        "RpcPipe_KeyUp",
        (ctypes.c_char_p, ctypes.c_uint32),
    )
    return key_down, key_up


def _load_voice_stop_api() -> tuple[RpcFunction, int]:
    if sys.platform != "win32":
        raise DoubaoRpcUnavailableError("Doubao RPC is Windows-only")

    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise DoubaoRpcUnavailableError("ctypes.WinDLL is unavailable")

    dll_path = _resolve_rpc_dll_path()
    layout = _verified_voice_stop_layout(dll_path)
    if layout is None:
        raise DoubaoRpcUnavailableError(
            "Doubao voice-stop RPC build is not verified"
        )
    try:
        library = loader(dll_path)
    except OSError as exc:
        raise DoubaoRpcUnavailableError(
            f"could not load Doubao rpc.dll: {exc}"
        ) from exc
    function = _configure_function(
        library,
        "RpcPipe_SimpleMessageEx",
        (
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_char_p,
        ),
    )
    return function, layout[2]


def clear_cached_api() -> None:
    """Clear the lazy DLL handle, primarily for tests and app restarts."""

    _load_api.cache_clear()


def send_voice_press_stop(
    *,
    endpoint: str = DEFAULT_PIPE,
    context: Optional[bytes] = None,
) -> None:
    """Ask the verified Doubao service to finalize active voice input.

    ``VOICE_PRESS_STOP`` is Doubao's own normal-stop message.  The input
    method's registered TSF notification sink remains responsible for
    committing the finalized text into the focused editor.
    """

    stop, stop_wparam = _load_voice_stop_api()
    try:
        result = stop(
            endpoint.encode("ascii"),
            VOICE_PRESS_STOP_MESSAGE,
            stop_wparam,
            0,
            context,
        )
    except (OSError, ValueError) as exc:
        raise DoubaoRpcCallError(
            f"Doubao voice-stop RPC failed: {exc}"
        ) from exc
    if int(result) != 0:
        raise DoubaoRpcCallError(
            f"Doubao voice-stop RPC returned nonzero status {int(result)}"
        )


def send_key_edge(
    vk_code: int,
    key_up: bool,
    *,
    endpoint: str = DEFAULT_PIPE,
    event_value: int = 0,
    context: Optional[bytes] = None,
) -> None:
    """Send one virtual-key edge through Doubao's own RPC input path.

    ``RpcPipe_KeyDown`` and ``RpcPipe_KeyUp`` return zero on the successful
    path.  A nonzero result is treated as a hard failure so callers do not
    silently mix a partially delivered RPC hold with a Win32 fallback.
    """

    key_down, key_up_function = _load_api()
    endpoint_bytes = endpoint.encode("ascii")
    try:
        if key_up:
            result = key_up_function(endpoint_bytes, int(vk_code))
        else:
            result = key_down(
                endpoint_bytes,
                int(vk_code),
                int(event_value),
                context,
            )
    except (OSError, ValueError) as exc:
        raise DoubaoRpcCallError(f"Doubao RPC key edge failed: {exc}") from exc

    if int(result) != 0:
        operation = "up" if key_up else "down"
        raise DoubaoRpcCallError(
            f"Doubao RPC key-{operation} returned nonzero status {int(result)}"
        )
