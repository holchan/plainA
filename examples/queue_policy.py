"""Plan a finite release and simulate claim responses without queue storage."""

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

    owner = {"workspace": "example", "object": "queue"}
    commands = {item_id: "example-claim-" + item_id for item_id in frozen}

    def simulated_claim(ids):
        claim_calls.append(ids)
        accepted = ids == ("ordinary",)
        return {"command_id": commands[ids[0]],
                "disposition": "accepted" if accepted else "rejected",
                "refs": {"instance": owner} if accepted else {}, "cursor": str(len(claim_calls)),
                "error": None if accepted else {
                    "code": "conflict", "message": "Item no longer pending",
                    "refs": [], "evidence": []}}

    result = release(frozen, simulated_claim, command_ids=commands, owner=owner)
    assert result.claimed == ("ordinary",)
    assert result.remaining == ("urgent",)
    assert claim_calls == [("ordinary",), ("urgent",)]
    print("Simulated confirmed:", result.claimed)
    print("Simulated remaining:", result.remaining)
    print("New plan:", plan("next", order(items, 30, Policy())))


if __name__ == "__main__":
    main()
