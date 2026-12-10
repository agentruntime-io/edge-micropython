# AgentRuntime Edge for MicroPython - TLS: the pinned roots, the SSL context and the clock.
# SPDX-License-Identifier: MIT
#
# Observed 2026-12-10: router.agentruntime.io serves *.agentruntime.io <- Amazon RSA 2048 M04 <- Amazon Root CA 1
# (Amazon Root CA 1 is also cross-signed by Starfield Services Root Certificate Authority - G2). Both roots are pinned
# so either path verifies; the same two roots as the Arduino library (src/edge/EdgeRootCA.h). Pass cadata= to Edge if
# the platform's chain changes.
#
# MicroPython's SSLContext.load_verify_locations() takes one DER certificate per call (its mbedTLS builds for the unix
# port and the Pico W have no PEM parser), so the roots are kept as base64 and loaded one by one.
import binascii
import sys

# Amazon Root CA 1 (DER, base64)
AMAZON_ROOT_CA_1 = (
    "MIIDQTCCAimgAwIBAgITBmyfz5m/jAo54vB4ikPmljZbyjANBgkqhkiG9w0BAQsF"
    "ADA5MQswCQYDVQQGEwJVUzEPMA0GA1UEChMGQW1hem9uMRkwFwYDVQQDExBBbWF6"
    "b24gUm9vdCBDQSAxMB4XDTE1MDUyNjAwMDAwMFoXDTM4MDExNzAwMDAwMFowOTEL"
    "MAkGA1UEBhMCVVMxDzANBgNVBAoTBkFtYXpvbjEZMBcGA1UEAxMQQW1hem9uIFJv"
    "b3QgQ0EgMTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBALJ4gHHKeNXj"
    "ca9HgFB0fW7Y14h29Jlo91ghYPl0hAEvrAIthtOgQ3pOsqTQNroBvo3bSMgHFzZM"
    "9O6II8c+6zf1tRn4SWiw3te5djgdYZ6k/oI2peVKVuRF4fn9tBb6dNqcmzU5L/qw"
    "IFAGbHrQgLKm+a/sRxmPUDgH3KKHOVj4utWp+UhnMJbulHheb4mjUcAwhmahRWa6"
    "VOujw5H5SNz/0egwLX0tdHA114gk957EWW67c4cX8jJGKLhD+rcdqsq08p8kDi1L"
    "93FcXmn/6pUCyziKrlA4b9v7LWIbxcceVOF34GfID5yHI9Y/QCB/IIDEgEw+OyQm"
    "jgSubJrIqg0CAwEAAaNCMEAwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMC"
    "AYYwHQYDVR0OBBYEFIQYzIU07LwMlJQuCFmcx7IQTgoIMA0GCSqGSIb3DQEBCwUA"
    "A4IBAQCY8jdaQZChGsV2USggNiMOruYou6r4lK5IpDB/G/wkjUu0yKGX9rbxenDI"
    "U5PMCCjjmCXPI6T53iHTfIUJrU6adTrCC2qJeHZERxhlbI1Bjjt/msv0tadQ1wUs"
    "N+gDS63pYaACbvXy8MWy7Vu33PqUXHeeE6V/Uq2V8viTO96LXFvKWlJbYK8U90vv"
    "o/ufQJVtMVT8QtPHRh8jrdkPSHCa2XV4cdFyQzR1bldZwgJcJmApzyMZFo6IQ6XU"
    "5MsI+yMRQ+hDKXJioaldXgjUkK642M4UwtBV8ob2xJNDd2ZhwLnoQdeXeGADbkpy"
    "rqXRfboQnoZsG4q5WTP468SQvvG5"
)
# Starfield Services Root Certificate Authority - G2 (DER, base64)
STARFIELD_SERVICES_ROOT_G2 = (
    "MIID7zCCAtegAwIBAgIBADANBgkqhkiG9w0BAQsFADCBmDELMAkGA1UEBhMCVVMx"
    "EDAOBgNVBAgTB0FyaXpvbmExEzARBgNVBAcTClNjb3R0c2RhbGUxJTAjBgNVBAoT"
    "HFN0YXJmaWVsZCBUZWNobm9sb2dpZXMsIEluYy4xOzA5BgNVBAMTMlN0YXJmaWVs"
    "ZCBTZXJ2aWNlcyBSb290IENlcnRpZmljYXRlIEF1dGhvcml0eSAtIEcyMB4XDTA5"
    "MDkwMTAwMDAwMFoXDTM3MTIzMTIzNTk1OVowgZgxCzAJBgNVBAYTAlVTMRAwDgYD"
    "VQQIEwdBcml6b25hMRMwEQYDVQQHEwpTY290dHNkYWxlMSUwIwYDVQQKExxTdGFy"
    "ZmllbGQgVGVjaG5vbG9naWVzLCBJbmMuMTswOQYDVQQDEzJTdGFyZmllbGQgU2Vy"
    "dmljZXMgUm9vdCBDZXJ0aWZpY2F0ZSBBdXRob3JpdHkgLSBHMjCCASIwDQYJKoZI"
    "hvcNAQEBBQADggEPADCCAQoCggEBANUMOsQq+U7i9b4Zl1+OiFOxHz/Lz58gE20p"
    "OsgPfTz3a3Y4Y9k2YKibXlwAgLIvWX/2h/klQ4bnaRtSmpDhcePYLQ1Ob/bISdm2"
    "8xpWriu2dBTrz/sm4xq6HZYuajtYlIlHVv8loJNwU4PahHQUw2eeBGg6345AWh1K"
    "Ts9DkTvnVtYAcMtS7nt9rjrnvDH5RfbCYM8TWQIrgMw0R9+53pBlbQLPLJGmpufe"
    "hRhJfGZOozptqbXuNC66DQO4M99H67FrjSXZm86B0UVGMpZwh94CDklDhbZsc7tk"
    "6mFBrMnUVN+HL8cisibMn1lUaJ/8viovxFUcdUBgF4UCVTmLfwUCAwEAAaNCMEAw"
    "DwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAQYwHQYDVR0OBBYEFJxfAN+q"
    "AdcwKziIorhtSpzyEZGDMA0GCSqGSIb3DQEBCwUAA4IBAQBLNqaEd2ndOxmfZyMI"
    "bw5hyf2E3F/YNoHN2BtBLZ9g3ccaaNnRbobhiCPPE95Dz+I0swSdHynVv/heyNXB"
    "ve6SbzJ08pGCL72CQnqtKrcgfU28elUSwhXqvfdqlS5sdJ/PHLTyxQGjhdByPq1z"
    "qwubdQxtRbeOlKyWN7Wg0I8VRw7j6IPdj/3vQQF3zCepYoUz8jcI73HPdwbeyBkd"
    "iEDPfUYd/x7H4c7/I9vG+o1VTqkC50cRRj70/b17KSa7qWFiNyi2LSr2EIZkyXCn"
    "0q23KXB56jzaYyWf/Wi3MOxw+3WKt21gZ7IeyLnp2KhvAotnDU0mV3HaIPzBSlCN"
    "sSi6"
)
ROOTS = (AMAZON_ROOT_CA_1, STARFIELD_SERVICES_ROOT_G2)

MIN_YEAR = 2025  # a clock before this is taken as unset


def pem(b64):
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"


def der_list(cadata=None):
    """The certificates to trust as a list of DER bytes: the pinned roots, or cadata (PEM text with one or more
    certificates, DER bytes, or a list of either)."""
    if cadata is None:
        return [binascii.a2b_base64(b) for b in ROOTS]
    if isinstance(cadata, (list, tuple)):
        out = []
        for c in cadata:
            out.extend(der_list(c))
        return out
    text = cadata.decode() if isinstance(cadata, bytes) and cadata[:5] == b"-----" else cadata
    if isinstance(text, str):
        out = []
        body = None
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("-----BEGIN CERTIFICATE"):
                body = []
            elif line.startswith("-----END CERTIFICATE"):
                if body is not None:
                    out.append(binascii.a2b_base64("".join(body)))
                body = None
            elif body is not None and line:
                body.append(line)
        if not out:
            raise ValueError("no certificate in cadata")
        return out
    return [bytes(cadata)]


def context(cadata=None):
    """An SSL context that requires a certificate chaining to the pinned roots (or to cadata)."""
    import ssl

    ders = der_list(cadata)
    if sys.implementation.name == "micropython":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.verify_mode = ssl.CERT_REQUIRED  # MicroPython's default is CERT_NONE, even for a client context
        for der in ders:
            ctx.load_verify_locations(cadata=der)
        return ctx
    return ssl.create_default_context(cadata=b"".join(ders))


def clock_set():
    import time

    return time.gmtime()[0] >= MIN_YEAR


def ensure_clock(log=None):
    """Sets the clock with ntptime when it looks unset. MicroPython's ESP32 and Pico W builds check certificate dates,
    so a board that just booted (clock in 2000 or 2021) fails the TLS handshake until the clock is set. Carries on
    when NTP fails; the connection attempt then fails and is retried with backoff."""
    if clock_set():
        return True
    try:
        import ntptime

        ntptime.settime()
    except Exception as e:
        if log:
            log("ntptime failed: %s" % e)
        return False
    return clock_set()
