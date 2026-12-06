"""Finite release planning with an injected receipt fixture; no real queue."""

from plaina.queue_policy import Item, Policy, order, plan, release


def main():
    items = [Item("ordinary", 0, 0, 0), Item("urgent", 1, 30, 1),
             Item("blocked", 100, 0, 2, eligible=False)]
    frozen = plan("drain", order(items, now=30, policy=Policy()), batch_size=2)
    claim_calls = []
    print("Plan:", frozen)
    print("Planning claim calls:", len(claim_calls))

    # A late arrival is available only to a subsequent explicit plan.
    items.append(Item("late", 100, 30, 3))

    def fixture_claim(ids):
        claim_calls.append(ids)
        accepted = ids == ("ordinary",)
        return {"command_id": "example-claim-" + ids[0],
                "disposition": "accepted" if accepted else "rejected",
                "refs": {}, "cursor": str(len(claim_calls)),
                "error": None if accepted else {
                    "code": "conflict", "message": "Fixture claim refused",
                    "refs": [], "evidence": []}}

    result = release(frozen, fixture_claim)
    assert result.claimed == ("ordinary",)
    assert result.remaining == ("urgent",)
    assert claim_calls == [("ordinary",), ("urgent",)]
    print("Fixture confirmed:", result.claimed)
    print("Fixture remaining:", result.remaining)
    print("New plan:", plan("next", order(items, 30, Policy())))


if __name__ == "__main__":
    main()
