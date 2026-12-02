# TLS certificate expired
Symptoms: x509: certificate has expired or is not yet valid; TLS handshake errors.
Fix: renew the certificate (cert-manager); restart pods that cache it.
