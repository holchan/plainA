"""Literal Cartesian oracles and installed-candidate Runtime persistence checks."""

from contextlib import closing
from copy import deepcopy
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlparse
from urllib.request import url2pathname
import uuid
import zipfile

import pytest

from plaina import json_product, node_library
from plaina.api import ApiError
from plaina.definitions import text_definition
from plaina.runtime import open_workspace
from plaina.serialization import Limits, encode_json


ROOT = Path(__file__).resolve().parents[1]
MESSAGE = "JSON array product rejected the request"
LIMITS = Limits(max_bytes=65536, max_depth=16, max_values=16384)


@pytest.fixture(scope="session", autouse=True)
def installed_candidate():
    """Bind every behavioral check to the real wheel and matching source bytes."""
    distribution = importlib.metadata.distribution("plaina")
    direct = json.loads(distribution.read_text("direct_url.json"))
    wheel = Path(url2pathname(urlparse(direct["url"]).path))
    assert wheel.suffix == ".whl" and wheel.is_file(), "Install an owned candidate wheel"
    artifact = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert direct["archive_info"]["hashes"]["sha256"] == artifact
    with zipfile.ZipFile(wheel) as archive:
        for module in (json_product, node_library, importlib.import_module("plaina.text")):
            path = Path(module.__file__).resolve()
            assert not path.is_relative_to(ROOT / "src"), "Use isolated installed candidate"
            assert path.read_bytes() == archive.read("plaina/" + path.name)
            assert path.read_bytes() == (ROOT / "src" / "plaina" / path.name).read_bytes()
    return artifact


def _tag(value):
    return {"kind": "json", "value": value}


def _command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                              "op": operation, "args": args})
    assert receipt["disposition"] == "accepted", receipt
    assert receipt["error"] is None, receipt
    return receipt


def _publish(runtime, owner, module=None, *, name=None, content=None):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, (
        "Retained workflow requires a real installed wheel artifact identity; "
        "install the candidate wheel into an isolated target and set PYTHONPATH"
    )
    if module is not None:
        module_path = Path(module.__file__).resolve()
        assert not module_path.is_relative_to(ROOT / "src"), "Use the installed candidate"
        data = module_path.read_bytes()
        assert data == (ROOT / "src" / "plaina" / module_path.name).read_bytes()
        name = module_path.name
    else:
        data = content
    file = _command(runtime, "file.create", {
        "owner": owner, "relative_path": name,
        "content": data.decode("utf-8"), "encoding": "utf-8", "immutable": True,
    })["refs"]["file"]
    capture = _command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    retained = runtime.read({"kind": "capture", "capture": capture})
    assert retained["value"] == {"kind": "text", "value": data.decode("utf-8")}
    assert retained["sources"][0]["revision"] == runtime.inspect(capture)["revision"]
    return {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact,
            "entrypoint": "unused"}


def _put(runtime, body):
    ref = _command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def _add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def _connect(source, target, port="input"):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": 0, "read": "current",
    }}


def _edit(runtime, root, edits):
    return _command(runtime, "graph.edit", {
        "composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits,
    })["refs"]


def _execution_count(runtime):
    with closing(sqlite3.connect(runtime.workspace.database)) as connection:
        return connection.execute("SELECT count(*) FROM executions").fetchone()[0]


def _submit_args(node, definition, inputs=None):
    return {"target": {"node": node, "port": "run"},
            "expected_definition": definition["revision"],
            "inputs": inputs or {}, "parent": None}


def _output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"],
            "port": "value"}


def _set_text(runtime, node, document):
    return _command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})



def _workflow(runtime):
    root = _command(runtime, "composition.create", {"name": "Parameter matrix"})["refs"]["composition"]
    product_code = _publish(runtime, root, json_product)
    library_code = _publish(runtime, root, node_library)
    text_code = _publish(runtime, root, importlib.import_module("plaina.text"))
    definitions = {
        "text": _put(runtime, text_definition(text_code)),
        "decode": _put(runtime, node_library.node_definition(library_code, "decode_json")),
        "product": _put(runtime, json_product.product_definition(product_code)),
        "select": _put(runtime, node_library.node_definition(library_code, "select")),
        "encode": _put(runtime, node_library.node_definition(library_code, "encode_json")),
    }
    edits = [_add("left_text", definitions["text"], state={"text": '["A","B"]'}),
             _add("right_text", definitions["text"], state={"text": '[1,2]'}),
             _add("left_decode", definitions["decode"]),
             _add("right_decode", definitions["decode"]),
             _add("product", definitions["product"]),
             _add("select", definitions["select"], {"path": _tag([2])}),
             _add("encode", definitions["encode"]),
             _connect("left_text", "left_decode"),
             _connect("right_text", "right_decode"),
             _connect("left_decode", "product", "left"),
             _connect("right_decode", "product", "right"),
             _connect("product", "select"), _connect("select", "encode")]
    return _edit(runtime, root, edits), definitions


def _assert_error(error, code):
    assert error == {"code": code, "message": MESSAGE, "refs": [], "evidence": []}


def test_literal_order_duplicates_types_and_independent_nested_members():
    assert json_product.product_values(["A", "B"], [1, 2]) == [
        ["A", 1], ["A", 2], ["B", 1], ["B", 2]]
    values = [None, False, 0, 0.0, -0.0, True, "", [], {"__proto__": [1]}]
    result = json_product.product_values(values, ["x", "x"])
    assert encode_json(result) == (
        b'[[null,"x"],[null,"x"],[false,"x"],[false,"x"],[0,"x"],[0,"x"],'
        b'[0.0,"x"],[0.0,"x"],[-0.0,"x"],[-0.0,"x"],[true,"x"],[true,"x"],'
        b'["","x"],["","x"],[[],"x"],[[],"x"],'
        b'[{"__proto__":[1]},"x"],[{"__proto__":[1]},"x"]]')
    # Both sides and repeated authored members may alias the same caller tree.
    shared = {"a/b.": [False, None]}
    left, right = [shared, shared], [shared, shared]
    original = encode_json({"left": left, "right": right})
    detached = json_product.product_values(left, right)
    detached[0][0]["a/b."].append("changed")
    assert encode_json({"left": left, "right": right}) == original
    assert detached[0][1] == detached[1][0] == detached[2][0] == detached[3][1] == shared
    shared["later"] = 1
    assert "later" not in detached[1][1]


@pytest.mark.parametrize("left,right", [([], []), ([], [1]), ([1], []), ([], [0] * 1024)])
def test_empty_side_yields_empty_matrix(left, right):
    assert json_product.product_values(left, right) == []


@pytest.mark.parametrize("later,code", [
    (object(), "invalid_command"), (float("nan"), "invalid_command"),
    (float("inf"), "invalid_command"), (float("-inf"), "invalid_command"),
    ({1: "private"}, "invalid_command"), ((1,), "invalid_command"),
    (b"private", "invalid_command"), ("private\ud800", "invalid_utf8"),
    ({"private\udfff": 1}, "invalid_utf8"),
])
@pytest.mark.parametrize("side", ["left", "right"])
def test_complete_inputs_validated_even_with_empty_other_side(later, code, side):
    operands = {"left": [], "right": []}
    operands[side] = ["valid", later]
    with pytest.raises(ApiError) as failure:
        json_product.product_values(**operands)
    _assert_error(failure.value.error, code)


@pytest.mark.parametrize("value", [None, {}, (), "private", 0, False])
@pytest.mark.parametrize("side", ["left", "right"])
def test_only_builtin_arrays_are_operands(value, side):
    operands = {"left": [], "right": []}
    operands[side] = value
    with pytest.raises(ApiError) as failure:
        json_product.product_values(**operands)
    _assert_error(failure.value.error, "invalid_command")


def test_cycles_and_subclasses_rejected_in_later_members():
    class List(list):
        pass

    class Dict(dict):
        pass

    class String(str):
        pass

    class Integer(int):
        pass

    class Float(float):
        pass

    cycle = []
    cycle.append(cycle)
    for left, right in [(List(), []), ([], List()), *[
        ([], ["valid", member]) for member in (
            List(), Dict(), String("private"), Integer(1), Float(1.0), cycle)]]:
        with pytest.raises(ApiError) as failure:
            json_product.product_values(left, right)
        _assert_error(failure.value.error, "invalid_command")
    assert cycle[0] is cycle


def test_pair_cap_and_complete_combined_request_budgets():
    matrix = json_product.product_values(list(range(32)), list(range(32)))
    assert len(matrix) == 1024
    assert matrix[:3] == [[0, 0], [0, 1], [0, 2]]
    assert matrix[31:34] == [[0, 31], [1, 0], [1, 1]]
    assert matrix[-1] == [31, 31]
    encode_json(_tag(matrix), limits=LIMITS)
    for left, right in [([0] * 33, [0] * 32), ([0] * 1025, []),
                        ([], [0] * 1025),
                        (["x" * 32760], ["y" * 32760]),
                        ([[0] * 8190], [[0] * 8190])]:
        with pytest.raises(ApiError) as failure:
            json_product.product_values(left, right)
        _assert_error(failure.value.error, "size_limit")


def test_expanded_tagged_output_byte_value_and_depth_limits():
    overhead = len(encode_json(_tag([["", 0]])))
    exact = "x" * (65536 - overhead)
    assert len(encode_json(_tag([[exact, 0]]), limits=LIMITS)) == 65536
    assert json_product.product_values([exact], [0]) == [[exact, 0]]
    # These requests all fit. Only the complete expanded tagged result overflows.
    nested = 0
    for _ in range(13):
        nested = [nested]
    assert json_product.product_values([nested], [0]) == [[nested, 0]]
    assert len(json_product.product_values([[0] * 12] * 32, [0] * 32)) == 1024
    for left, right in [([exact + "x"], [0]), (["x" * 100] * 32, [0] * 32),
                        ([[0] * 13] * 32, [0] * 32), ([[nested]], [0])]:
        encode_json({"left": left, "right": right}, limits=LIMITS)
        with pytest.raises(ApiError) as failure:
            json_product.product_values(left, right)
        _assert_error(failure.value.error, "size_limit")


def test_definition_is_ordinary_pure_detached_and_has_no_defaults():
    code = {"source": {"workspace": "w", "object": "capture"},
            "sha256": "a" * 64, "artifact_sha256": "b" * 64, "entrypoint": "unused"}
    original = deepcopy(code)
    body = json_product.product_definition(code)
    schema = {"type": "object", "required": ["kind", "value"],
              "additionalProperties": False,
              "properties": {"kind": {"const": "json"}, "value": {}}}
    assert body["ports"] == [
        {"id": key, "direction": "in", "type": schema, "cardinality": "one", "mode": "value"}
        for key in ("left", "right")
    ] + [{"id": "run", "direction": "in", "type": {"type": "null"},
          "cardinality": "one", "mode": "action"},
         {"id": "value", "direction": "out", "type": schema,
          "cardinality": "one", "mode": "value"}]
    assert body["defaults"] == {}
    assert body["state"] == {"schema": {"type": "object", "additionalProperties": False}, "initial": {}}
    assert body["execution"] == {"behavior": "pure", "effects": []}
    assert body["implementation"] == {"kind": "python", "code": {**code, "entrypoint": "execute_product"}}
    body["implementation"]["code"]["source"]["object"] = "changed"
    body["ports"][0]["type"]["properties"]["kind"]["const"] = "changed"
    assert code == original
    assert body["ports"][1]["type"] == schema
    assert json_product.product_definition(code)["ports"][0]["type"] == schema


def _input_sources(runtime, refs, definitions, side):
    return [{"kind": "state", "ref": refs[side + "_text"],
             "revision": runtime.inspect(refs[side + "_text"])["body"]["state_revision"]},
            {"kind": "definition", **definitions["text"]},
            {"kind": "definition", **definitions["decode"]}]


def test_editable_decoded_lists_retain_matrix_and_reopen_without_replaying(tmp_path, monkeypatch,
                                                                         installed_candidate):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        assert runtime.describe()["artifact_sha256"] == installed_candidate
        refs, definitions = _workflow(runtime)
        left_sources = _input_sources(runtime, refs, definitions, "left")
        right_sources = _input_sources(runtime, refs, definitions, "right")
        assert _execution_count(runtime) == 0
        assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '["B",1]'}
        assert runtime.evaluate({"node": refs["product"], "port": "value"})["value"] == _tag([
            ["A", 1], ["A", 2], ["B", 1], ["B", 2]])
        assert _execution_count(runtime) == 0
        command = {"id": "retain-matrix", "op": "execution.submit",
                   "args": _submit_args(refs["product"], definitions["product"])}
        receipt = runtime.invoke(command)
        assert receipt["disposition"] == "accepted" and receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["definition"] == definitions["product"]
        assert execution["inputs"] == {
            "left": {"value": _tag(["A", "B"]), "sources": left_sources},
            "right": {"value": _tag([1, 2]), "sources": right_sources}}
        saved = runtime.read(_output(receipt))
        # Shared definition references are deduplicated by Runtime provenance.
        expected_sources = left_sources + [right_sources[0]] + [
            {"kind": "definition", **definitions["product"]}]
        assert saved == {"value": _tag([["A", 1], ["A", 2], ["B", 1], ["B", 2]]),
                         "sources": expected_sources}
        assert execution["outputs"] == {"value": saved}
        assert _execution_count(runtime) == 1  # One occurrence, never one per pair.
        _set_text(runtime, refs["right_text"], '[3]')
        assert _execution_count(runtime) == 1
        assert runtime.evaluate({"node": refs["product"], "port": "value"})["value"] == _tag([
            ["A", 3], ["B", 3]])
        later = runtime.invoke({**command, "id": "retain-fresh-matrix"})
        assert later["error"] is None
        fresh = runtime.inspect(later["refs"]["execution"])["body"]
        assert fresh["status"] == "succeeded"
        assert fresh["inputs"] == {
            "left": execution["inputs"]["left"],
            "right": {"value": _tag([3]), "sources": _input_sources(runtime, refs, definitions, "right")}}
        assert fresh["inputs"]["right"]["sources"][0] != right_sources[0]
        later_saved = runtime.read(_output(later))
        assert later_saved["value"] == _tag([["A", 3], ["B", 3]])
        assert runtime.read(_output(receipt)) == saved
        assert _execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        calls = []

        def forbidden_read(*args, **kwargs):
            calls.append("fresh evaluation")
            raise AssertionError("Replay must not load a leaf or read a source")

        with monkeypatch.context() as replay:
            replay.setattr(runtime, "_leaf", forbidden_read)
            replay.setattr(runtime.sources, "read", forbidden_read)
            assert runtime.invoke(command) == receipt
            assert calls == []
        assert runtime.read(_output(receipt)) == saved
        assert runtime.read(_output(later)) == later_saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.inspect(later["refs"]["execution"])["body"] == fresh
        assert _execution_count(runtime) == 2


@pytest.mark.parametrize("left,right,code", [
    ([1], {"private": "not an array"}, "invalid_command"),
    ([0] * 33, [0] * 32, "size_limit"),
    (["x" * 100] * 32, [0] * 32, "size_limit"),
])
def test_semantic_failure_retained_then_corrected_with_fresh_command(tmp_path, left, right, code):
    workspace = tmp_path / "workspace"
    with open_workspace(workspace) as runtime:
        root = _command(runtime, "composition.create", {"name": "Recovery"})["refs"]["composition"]
        definition = _put(runtime, json_product.product_definition(_publish(runtime, root, json_product)))
        node = _edit(runtime, root, [_add("product", definition)])["product"]
        args = _submit_args(node, definition, {"left": _tag(left), "right": _tag(right)})
        failed_receipt = _command(runtime, "execution.submit", args, "failed-product")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["dispatch"] == "not_dispatched"
        _assert_error(failed["error"], code)
        assert failed["inputs"] == {"left": {"value": _tag(left), "sources": []},
                                    "right": {"value": _tag(right), "sources": []}}
        assert runtime.read(_output(failed_receipt))["error"]["code"] == "execution_unsuccessful"
        corrected = _submit_args(node, definition, {"left": _tag(["fixed"]), "right": _tag([None, False])})
        recovered = _command(runtime, "execution.submit", corrected, "corrected-product")
        assert runtime.read(_output(recovered))["value"] == _tag([["fixed", None], ["fixed", False]])
        assert _execution_count(runtime) == 2
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
        assert _command(runtime, "execution.submit", args, "failed-product") == failed_receipt
        assert _command(runtime, "execution.submit", corrected, "corrected-product") == recovered
        assert runtime.read(_output(recovered))["value"] == _tag([["fixed", None], ["fixed", False]])
        assert _execution_count(runtime) == 2


@pytest.mark.parametrize("inputs,code", [
    ({"left": _tag([1])}, "missing_port"),
    ({"right": _tag([1])}, "missing_port"),
    ({"left": _tag([1]), "right": {"kind": "text", "value": "private"}}, "invalid_command"),
    ({"left": {"kind": "text", "value": "private"}, "right": _tag([1])}, "invalid_command"),
])
def test_missing_or_wrong_tag_refused_before_admission(tmp_path, inputs, code):
    with open_workspace(tmp_path / "workspace") as runtime:
        root = _command(runtime, "composition.create", {"name": "Admission"})["refs"]["composition"]
        definition = _put(runtime, json_product.product_definition(_publish(runtime, root, json_product)))
        node = _edit(runtime, root, [_add("product", definition)])["product"]
        receipt = runtime.invoke({"id": "refused", "op": "execution.submit",
                                  "args": _submit_args(node, definition, inputs)})
        assert receipt["disposition"] == "rejected" and receipt["refs"] == {}
        assert receipt["error"]["code"] == code
        assert _execution_count(runtime) == 0
