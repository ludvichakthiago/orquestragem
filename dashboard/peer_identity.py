"""Who is on the other side of a loopback connection accepted by the panel (Windows only).

peer_sid(sock): finds the client's row in the TCP table (GetExtendedTcpTable, IPv4 and IPv6) by its
source address/port, opens that PID with PROCESS_QUERY_LIMITED_INFORMATION and reads the token user
SID. Fail closed: any error, a non-loopback peer, a missing row, System/Idle, a WSL/Hyper-V host
process (mirrored networking attributes WSL sockets to them) or a row that no longer belongs to the
same PID after the handle was opened (PID reuse) gives None. is_owner(sock) compares with the SID of
this process. Only stdlib and ctypes.
"""
import ctypes
import ipaddress
import os
import socket
import struct

AF_INET, AF_INET6 = 2, 23
TCP_TABLE_OWNER_PID_ALL = 5
ERROR_INSUFFICIENT_BUFFER = 122
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
SYSTEM_PIDS = frozenset({0, 4})
# WSL (mirrored or NAT) and Hyper-V hosts: a connection they own came from a Linux VM, not the owner.
WSL_IMAGES = frozenset({'vmmem', 'vmmemwsl', 'wslservice.exe', 'wslhost.exe', 'wsl.exe', 'wslrelay.exe',
                        'vmcompute.exe', 'vmwp.exe', 'wslg.exe', 'msrdc.exe'})

if os.name == 'nt':
    from ctypes import wintypes
    _iphlp = ctypes.WinDLL('iphlpapi', use_last_error=True)
    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _adv = ctypes.WinDLL('advapi32', use_last_error=True)
    _iphlp.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                           wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    _iphlp.GetExtendedTcpTable.restype = wintypes.DWORD
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    _adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.POINTER(wintypes.DWORD)]
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]

    class _Row4(ctypes.Structure):
        _fields_ = [('state', wintypes.DWORD), ('local_addr', wintypes.DWORD), ('local_port', wintypes.DWORD),
                    ('remote_addr', wintypes.DWORD), ('remote_port', wintypes.DWORD), ('pid', wintypes.DWORD)]

    class _Row6(ctypes.Structure):
        _fields_ = [('local_addr', ctypes.c_ubyte * 16), ('local_scope', wintypes.DWORD),
                    ('local_port', wintypes.DWORD), ('remote_addr', ctypes.c_ubyte * 16),
                    ('remote_scope', wintypes.DWORD), ('remote_port', wintypes.DWORD),
                    ('state', wintypes.DWORD), ('pid', wintypes.DWORD)]

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [('sid', ctypes.c_void_p), ('attributes', wintypes.DWORD)]


def _normal(address):
    """ipaddress object; IPv4-mapped IPv6 becomes IPv4 (a dual-stack socket reports it that way)."""
    ip = ipaddress.ip_address(str(address).split('%', 1)[0])
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


def _endpoint(name):
    return _normal(name[0]), int(name[1])


def _port(value):
    return socket.ntohs(value & 0xFFFF)


def _rows(family):
    """[(local_ip, local_port, remote_ip, remote_port, pid)] of one address family."""
    size = wintypes.DWORD(0)
    buffer = None
    for _ in range(8):  # the table can grow between the two calls
        result = _iphlp.GetExtendedTcpTable(buffer, ctypes.byref(size), False, family,
                                            TCP_TABLE_OWNER_PID_ALL, 0)
        if result == 0:
            break
        if result != ERROR_INSUFFICIENT_BUFFER:
            raise OSError('GetExtendedTcpTable failed: %d' % result)
        buffer = ctypes.create_string_buffer(size.value + 4096)
        size = wintypes.DWORD(len(buffer))
    else:
        raise OSError('GetExtendedTcpTable kept growing')
    if buffer is None:
        return []
    count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD))[0]
    kind = _Row4 if family == AF_INET else _Row6
    if 4 + count * ctypes.sizeof(kind) > len(buffer):
        raise OSError('truncated TCP table')
    table = (kind * count).from_buffer_copy(buffer, 4)
    out = []
    for row in table:
        if family == AF_INET:
            local = ipaddress.IPv4Address(struct.pack('<I', row.local_addr))
            remote = ipaddress.IPv4Address(struct.pack('<I', row.remote_addr))
        else:
            local, remote = (_normal(ipaddress.IPv6Address(bytes(row.local_addr))),
                             _normal(ipaddress.IPv6Address(bytes(row.remote_addr))))
        out.append((local, _port(row.local_port), remote, _port(row.remote_port), row.pid))
    return out


def find_pid(peer, local):
    """PID that owns the client end (local side == peer, remote side == our socket); None if absent
    or ambiguous."""
    pids = {pid for family in (AF_INET, AF_INET6) for (la, lp, ra, rp, pid) in _rows(family)
            if (la, lp) == peer and (ra, rp) == local}
    return pids.pop() if len(pids) == 1 else None


def _open_process(pid):
    return _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid) or None


def _image_name(handle):
    size = wintypes.DWORD(1024)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not _k32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
        return None
    return buffer.value


def _token_sid(process):
    token = wintypes.HANDLE()
    if not _adv.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        needed = wintypes.DWORD(0)
        _adv.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        if not _adv.GetTokenInformation(token, TOKEN_USER_CLASS, buffer, needed, ctypes.byref(needed)):
            return None
        sid = _SidAndAttributes.from_buffer(buffer).sid
        text = wintypes.LPWSTR()
        if not sid or not _adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            return None
        try:
            return text.value or None
        finally:
            _k32.LocalFree(text)
    finally:
        _k32.CloseHandle(token)


_OWN = []


def own_sid():
    """SID of this process (the panel), or None when it cannot be read."""
    if os.name != 'nt':
        return None
    if not _OWN:
        sid = _token_sid(_k32.GetCurrentProcess())
        if sid is None:
            return None
        _OWN.append(sid)
    return _OWN[0]


def peer_sid(sock):
    """SID of the process at the other end of an accepted loopback TCP socket, or None."""
    found = peer_process(sock)
    return found[1] if found else None


def peer_process(sock):
    """(image path, SID) of the loopback peer process, or None. Same fail-closed rules as peer_sid."""
    if os.name != 'nt':
        return None
    try:
        peer, local = _endpoint(sock.getpeername()), _endpoint(sock.getsockname())
        if not (peer[0].is_loopback and local[0].is_loopback):
            return None
        pid = find_pid(peer, local)
        if pid is None or pid in SYSTEM_PIDS:
            return None
        handle = _open_process(pid)
        if not handle:
            return None
        try:
            image = _image_name(handle)
            if not image or os.path.basename(image).casefold() in WSL_IMAGES:
                return None
            sid = _token_sid(handle)
            # The open handle pins the PID; the row must still belong to it (no reuse in between).
            if sid is None or find_pid(peer, local) != pid:
                return None
            return image, sid
        finally:
            _k32.CloseHandle(handle)
    except Exception:
        return None


def is_owner(sock):
    mine = own_sid()
    return mine is not None and peer_sid(sock) == mine


LOCAL_SYSTEM = 'S-1-5-18'


def is_tailscaled(sock):
    """True only when the peer is tailscaled.exe running as LocalSystem (the `tailscale serve` proxy)."""
    found = peer_process(sock)
    return bool(found) and os.path.basename(found[0]).casefold() == 'tailscaled.exe' and found[1] == LOCAL_SYSTEM
