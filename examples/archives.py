"""Export retained notes, inspect ZIP text through a read leaf, publish selection.

Run with an installed plainA wheel containing archives, runtime and File support.
All files belong to this example's temporary directory.
Every archive member is validated before publication; Files are created separately.
"""

import base64
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import zipfile

import plaina.archives as archives
from plaina.runtime import open_workspace


def accepted(runtime, command_id, operation, args):
    receipt = runtime.invoke({"id": command_id, "op": operation, "args": args})
    if receipt["disposition"] != "accepted":
        raise RuntimeError(receipt["error"])
    return receipt["refs"]


def run(root):
    original = root / "notes.txt"
    original.write_bytes("alpha😀\r\nβeta\n".encode())
    with open_workspace(root / "workspace") as runtime:
        artifact = runtime.describe()["artifact_sha256"]
        if artifact is None:
            raise RuntimeError("Install a plainA wheel before running the node example")
        owner = accepted(runtime, "page", "composition.create", {"name": "Research"})["composition"]
        linked = accepted(runtime, "link", "file.reference", {"owner": owner, "path": str(original)})["file"]
        retained = accepted(runtime, "retain", "source.capture", {"file": linked})["capture"]
        original.write_text("later edit", encoding="utf-8")
        exported = archives.export_archive(runtime, [("研究/notes.txt", retained)])
        with zipfile.ZipFile(BytesIO(exported.data)) as independent:
            assert independent.testzip() is None
            assert independent.read("研究/notes.txt") == "alpha😀\r\nβeta\n".encode()
        encoded = accepted(runtime, "archive", "file.create", {
            "owner": owner, "relative_path": "Research/notes.zip.b64",
            "content": base64.b64encode(exported.data).decode("ascii"),
            "encoding": "utf-8", "immutable": True})["capture"]
        source_path = Path(archives.__file__).resolve()
        code_file = accepted(runtime, "code", "file.reference", {"owner": owner, "path": str(source_path)})["file"]
        code_capture = accepted(runtime, "code-capture", "source.capture", {"file": code_file})["capture"]
        code = {"source": code_capture, "sha256": sha256(source_path.read_bytes()).hexdigest(),
                "entrypoint": "execute_text", "artifact_sha256": artifact}
        definition = accepted(runtime, "definition", "definition.put", {
            "body": archives.archive_definition(code)})["definition"]
        node = accepted(runtime, "node", "graph.edit", {"composition": owner,
            "expected_revision": runtime.inspect(owner)["body"]["graph_revision"],
            "edits": [{"kind": "add", "child": {"key": "decode", "definition": {
                "ref": definition, "revision": runtime.inspect(definition)["revision"]},
                "settings": {"archive": {"kind": "capture", "value": encoded},
                             "member": {"kind": "text", "value": "研究/notes.txt"}}}}]})["decode"]
        observation = runtime.evaluate({"node": node, "port": "value"})
        if "error" in observation:
            raise RuntimeError(observation["error"])
        print("Retained text:", repr(observation["value"]["value"]))
        archive = archives.read_archive(runtime, encoded)
        print("Members:", [item["name"] for item in archives.list_members(archive)])
        receipts = archives.publish_text(runtime, archive, ["研究/notes.txt"], owner=owner,
                                         prefix="Research/import", command_id="extract")
        print("Published:", len(receipts), "immutable File")
        capture = receipts[0]["receipt"]["refs"]["capture"]
    with open_workspace(root / "workspace") as reopened:
        assert reopened.read({"kind": "capture", "capture": capture})["value"]["value"] == "alpha😀\r\nβeta\n"
        published = root / "workspace/.plaina/files/Research/import/研究/notes.txt"
        assert published.read_bytes() == "alpha😀\r\nβeta\n".encode("utf-8")
        print("Reopened bytes: exact")
    assert original.read_text(encoding="utf-8") == "later edit"


if __name__ == "__main__":
    with TemporaryDirectory(prefix="plaina-archives-") as directory:
        run(Path(directory))
