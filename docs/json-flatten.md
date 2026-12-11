# Flatten one JSON array level

`plaina.json_flatten` turns an array of arrays into one ordered array. It is a
pure ordinary node: it has no effects or mutable state, and only an explicit
`run` action creates an execution occurrence.

```python
from plaina.json_flatten import flatten_values

assert flatten_values([["first", 0], [False, None], ["first"]]) == [
    "first", 0, False, None, "first"
]
```

`flatten_values(values)` requires a built-in list whose every member is also a
built-in list. It copies each member in source order and flattens exactly that
one level. Duplicates, null, false, zero, numeric types, signed zero and nested
grandchildren are preserved; a grandchild list remains a list. Empty outer and
inner arrays succeed. Scalars, list subclasses, nonfinite numbers, unsupported
values, invalid Unicode, cycles and requests beyond the serialization budget
raise a payload-free `ApiError`. The complete request is validated before any
member is traversed, and the detached result is validated before it is returned.

`flatten_definition(code)` declares one tagged JSON input and output, a null
`run` action, empty pure state and no effects. Runtime validates the tagged
input before admission, captures the consumed observations and code revision,
and applies its own execution and retained-output limits. Construction,
preview and value-only consumers do not run the leaf or downstream effects.

Connect Text to Decode JSON, Decode JSON to Flatten, and Flatten to Encode JSON
for an editable workflow. For example, the literal document
`[["a",0],[false,null],["a"]]` produces the exact text
`["a",0,false,null,"a"]`. A correctly tagged JSON value with a scalar member
is admitted and records a failed execution; correct the producer and submit a
fresh command. Replaying an accepted command reads its retained result and does
not evaluate Flatten again.
