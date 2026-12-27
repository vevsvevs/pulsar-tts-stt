"""Compatibility with the 1.1.0 Publish preflight until main is promoted."""


def blob_url(digest):
    import gigaam
    for key in gigaam.V4_PARTS:
        files = gigaam.bundle_spec(key)["files"]
        for name in gigaam.files(key):
            if files[name]["sha256"] == digest:
                return gigaam.model_base(key) + name
    raise ValueError("Unpinned model")
