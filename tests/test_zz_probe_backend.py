def test_probe_backend():
    import os
    from bridge import backend, authz
    print("ENV BRIDGE_BACKEND =", os.environ.get("BRIDGE_BACKEND"))
    print("backend.BACKEND =", backend.BACKEND)
    print("authz.current_backend() =", authz.current_backend())
