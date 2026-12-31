# -*- coding: utf-8 -*-
"""Достройка цепочки сертификата через crypt32 Windows (п48.1
PROPOSALS.md).

Часть сайтов шлёт неполную цепочку сертификата (лист без
интермедиата); стандартный стек Python этого не чинит: его доверен-
ный банк ограничен, а AIA-докачку интермедиата делает только ОС
(поэтому браузеры открывают такие сайты, а urllib — нет).

Фикс: цепочку строит chain-движок Windows (CertGetCertificateChain;
AIA включён по умолчанию — недостающие интермедиаты докачиваются и
кэшируются ОС). Нелистовые сертификаты цепочки (интермедиаты, корень)
загружаются в SSL-контекст как якоря (load_verify_locations cadata),
запрос повторяется.

Безопасность: решение о доверии принимает ОС — CertGetCertificateChain
строит цепочку до корня системного хранилища (TrustStatus.dwError-
Status == 0 — полное доверие, включая подписи и сроки); OpenSSL
затем перепроверяет подпись листа якорями. Ревокацию не проверяем
(флаги CertGetCertificateChain не ставим: CRL/OCSP-докачка заморози-
вала бы запрос; браузеры относятся к ней как к best-effort).

Только Windows (crypt32); вне Windows — [] (вызывающий код отдаёт
обычную ошибку верификации). Реестр вызовов: лист берётся CERT_NONE-
хендшейком ТОЛЬКО для построения цепочки — контент загружается из
проверенного соединения с якорями.
"""
import ctypes
import socket
import ssl
import sys
from ctypes import wintypes

# ---- структуры crypt32 (раскладки по MSDN wincrypt.h) ------------------


class _CERT_CONTEXT(ctypes.Structure):
    _fields_ = [('dwCertEncodingType', wintypes.DWORD),
                ('pbCertEncoded', ctypes.POINTER(ctypes.c_ubyte)),
                ('cbCertEncoded', wintypes.DWORD),
                ('pCertInfo', ctypes.c_void_p),
                ('hCertStore', ctypes.c_void_p)]


class _CTL_USAGE(ctypes.Structure):          # CERT_ENHKEY_USAGE
    _fields_ = [('cUsageIdentifier', wintypes.DWORD),
                ('rgpszUsageIdentifier', ctypes.POINTER(ctypes.c_char_p))]


class _CERT_USAGE_MATCH(ctypes.Structure):
    _fields_ = [('dwType', wintypes.DWORD), ('Usage', _CTL_USAGE)]


class _CERT_CHAIN_PARA(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD),
                ('RequestedUsage', _CERT_USAGE_MATCH),
                ('RequestedIssuancePolicy', _CERT_USAGE_MATCH)]


class _CERT_TRUST_STATUS(ctypes.Structure):
    _fields_ = [('dwErrorStatus', wintypes.DWORD),
                ('dwInfoStatus', wintypes.DWORD)]


class _CERT_CHAIN_ELEMENT(ctypes.Structure):
    # нужны только cbSize и pCertContext (на x64 pointer по смещению 8)
    _fields_ = [('cbSize', wintypes.DWORD),
                ('pCertContext', ctypes.POINTER(_CERT_CONTEXT))]


class _CERT_SIMPLE_CHAIN(ctypes.Structure):
    # нужны только поля до rgpElement
    _fields_ = [('cbSize', wintypes.DWORD),
                ('TrustStatus', _CERT_TRUST_STATUS),
                ('cElement', wintypes.DWORD),
                ('rgpElement', ctypes.POINTER(
                    ctypes.POINTER(_CERT_CHAIN_ELEMENT)))]


class _CERT_CHAIN_CONTEXT(ctypes.Structure):
    _fields_ = [('cbSize', wintypes.DWORD),
                ('TrustStatus', _CERT_TRUST_STATUS),
                ('cChain', wintypes.DWORD),
                ('rgpChain', ctypes.POINTER(
                    ctypes.POINTER(_CERT_SIMPLE_CHAIN)))]


_X509_ASN_ENCODING = 0x00000001

_crypt32 = None
if sys.platform == 'win32':
    try:
        _crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
        _crypt32.CertCreateCertificateContext.restype = \
            ctypes.POINTER(_CERT_CONTEXT)
        _crypt32.CertCreateCertificateContext.argtypes = [
            wintypes.DWORD, ctypes.c_char_p, wintypes.DWORD]
        _crypt32.CertGetCertificateChain.restype = wintypes.BOOL
        _crypt32.CertGetCertificateChain.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_CERT_CONTEXT),
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(_CERT_CHAIN_PARA), wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(_CERT_CHAIN_CONTEXT))]
        _crypt32.CertFreeCertificateChain.restype = None
        _crypt32.CertFreeCertificateChain.argtypes = [
            ctypes.POINTER(_CERT_CHAIN_CONTEXT)]
        _crypt32.CertFreeCertificateContext.restype = wintypes.BOOL
        _crypt32.CertFreeCertificateContext.argtypes = [
            ctypes.POINTER(_CERT_CONTEXT)]
    except OSError:           # crypt32 недоступен — работаем без фикса
        _crypt32 = None


def _leaf_der(hostname, timeout=20.0):
    """DER листа через CERT_NONE handскейк — только для построения
    цепочки (контент берётся из проверенного соединения)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((hostname, 443),
                                  timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=hostname) as sock:
            return sock.getpeercert(True)


def _chain_ders(leaf_der):
    """Цепочка от DER листа через chain-движок Windows (AIA по
    умолчанию включён; ревокацию не проверяем — см. docstring).
    Возвращает (полное_доверие, [DER нелистовых элементов])."""
    ctx = _crypt32.CertCreateCertificateContext(
        _X509_ASN_ENCODING, leaf_der, len(leaf_der))
    if not ctx:
        return False, []
    try:
        para = _CERT_CHAIN_PARA()
        ctypes.memset(ctypes.byref(para), 0, ctypes.sizeof(para))
        para.cbSize = ctypes.sizeof(para)
        chain = ctypes.POINTER(_CERT_CHAIN_CONTEXT)()
        ok = _crypt32.CertGetCertificateChain(
            None, ctx, None, None, ctypes.byref(para), 0, None,
            ctypes.byref(chain))
        if not ok or not chain:
            return False, []
        try:
            cc = chain.contents
            if cc.TrustStatus.dwErrorStatus != 0:
                return False, []
            ders = []
            simple = cc.rgpChain[0].contents
            for i in range(simple.cElement):
                if i == 0:
                    continue        # лист — уже в соединении
                el = simple.rgpElement[i].contents
                cctx = el.pCertContext.contents
                ders.append(ctypes.string_at(cctx.pbCertEncoded,
                                             cctx.cbCertEncoded))
            return True, ders
        finally:
            _crypt32.CertFreeCertificateChain(chain)
    finally:
        _crypt32.CertFreeCertificateContext(ctx)


def anchors_for_host(hostname):
    """DER нелистовых сертификатов цепочки хоста (проверено ОС,
    AIA-докачка). [] — вне Windows/crypt32 недоступен/цепочка не
    строится или неполного доверия."""
    if sys.platform != 'win32' or _crypt32 is None:
        return []
    try:
        leaf = _leaf_der(hostname)
        ok, ders = _chain_ders(leaf)
    except (OSError, ssl.SSLError, ValueError):
        return []
    return ders if ok else []
