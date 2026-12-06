"""Keep an old source passage and publish an owned immutable message."""

from pathlib import Path
from tempfile import TemporaryDirectory

from plaina.sources import FileStore, SourceError


def main():
    with TemporaryDirectory(prefix="plaina-files-") as temporary:
        root = Path(temporary)
        external = root / "reference.txt"
        external.write_bytes(b"alpha\n\xce\xb2eta\n")
        workspace = root / "workspace"
        store = FileStore(workspace, "notes")
        owner = {"workspace": "notes", "object": "Research"}
        file = store.handle("file.reference", {"owner": owner, "path": str(external)},
                            operation_id="reference")["file"]
        old = store.read({"kind": "file_current", "file": file,
                          "selection": {"start": 6, "end": 10}})["value"]["value"]
        external.write_bytes(b"beta\n")
        latest = store.read({"kind": "file_current", "file": file})["value"]["value"]
        print("Current:", store.read({"kind": "capture", "capture": latest})["value"]["value"].strip())
        print("Retained:", store.read({"kind": "capture", "capture": old})["value"]["value"])
        message = store.handle("file.create", {
            "owner": owner, "relative_path": "Research/messages/answer.json",
            "content": '{"role":"assistant","text":"See the retained passage"}\n',
            "encoding": "utf-8", "immutable": True,
        }, operation_id="answer")
        print("Owned:", store.inspect(message["file"])[1]["path"])
        # A permanently invalid rename never leaves a publication to recover.
        try:
            store.handle("object.rename", {"target": message["file"],
                         "expected_revision": store.inspect(message["file"])[0],
                         "name": "x" * 270}, operation_id="invalid-name")
        except SourceError as exc:
            assert exc.error["code"] == "invalid_command"
        else:
            raise AssertionError("An overlong component must be rejected")
        external.unlink()
        reopened = FileStore(workspace, "notes")
        passage = reopened.read({"kind": "capture", "capture": old})["value"]["value"]
        assert passage == "\u03b2eta"
        assert (workspace / ".plaina/files/Research/messages/answer.json").read_bytes() == (
            b'{"role":"assistant","text":"See the retained passage"}\n')
        print("Reopened:", passage)


if __name__ == "__main__":
    main()
