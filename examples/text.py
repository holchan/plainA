"""Assemble a review request using the installed plainA package."""

from plaina.text import join, template, text


def main() -> None:
    instructions = text("Preserve input order and exact whitespace.")
    checks = text("Check empty inputs and Unicode: café / 東京.")
    body = join((instructions, checks), separator="\n")
    request = template("Review request:\n${body}", {"body": body})
    print(request)


if __name__ == "__main__":
    main()
