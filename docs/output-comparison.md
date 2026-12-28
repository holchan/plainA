# Review saved outputs together

Compare results across a provider change without calling either provider again.
These are historical observations, not current job status. A successful local
execution can have recorded a native job as `accepted`; reading it later does
not wait for completion, inspect or cancel the job, or update its handle.

## Wire the report

Capture the installed `plaina.output_comparison` module and publish
`saved_output_report_definition(code)` with its Python code record. Wire a
generic JSON list to `requests`. Use exact execution references from the
original submission receipts and the IDs of their saved JSON output ports.
For example, given execution references `pending` and `complete`:

```python
requests = [{"execution": complete, "port": "evidence"},
            {"execution": pending, "port": "evidence"},
            {"execution": complete, "port": "evidence"}]
```

Evaluate `value` for a read-only preview. Its JSON array contains one
`{execution, port, observation}` per selection in order, including duplicates.
Each `observation` keeps the original tagged JSON value and source list from
`execution_output`. The report inherits the saved sources, selection provenance
and report definition. Wire `value` to Projection's `input` with path
`["observation", "value", "value", "native", "status"]` to see, for example,
`["succeeded", "accepted", "succeeded"]`.

To keep the comparison, explicitly submit the report's `run` action. This
records the selected inputs and result as a new local execution. After editing
the list or reopening, read that execution's `value` with `execution_output`
to recover the saved report instead of evaluating the current list.

## Bounds and refusals

The node checks all 1–32 selectors for exact shape, strict Unicode and local
workspace before reading the first output. The input map including sources is
limited to 65,536 compact UTF-8 bytes, 16 container levels and 16,384 JSON value
occurrences. The complete leaf output, including repeated rows and their sources,
allows 1,048,576 bytes, 64 levels and 100,000 occurrences. Object keys count.
Runtime and downstream nodes also enforce their own limits.

A missing port, unfinished or unsuccessful execution, non-JSON value or limit
failure refuses the entire report. Correct the selection or shorten the list
and evaluate again. No prefix is returned.
