"""Recount both DeepSeek fields in the official metadata split."""
from pathlib import Path


def verify(inputs=Path("/opt/asb-input"), answer=Path("/app/answer.txt")):
    import pyarrow.parquet as pq
    from tokenizers import Tokenizer
    fields = ("deepseek_reasoning", "deepseek_solution")
    rows = pq.read_table(inputs / "metadata.parquet", columns=["domain", *fields])
    science = [row for row in rows.to_pylist() if row["domain"] in {"physics", "chemistry", "biology"}]
    if len(rows) != 1000 or len(science) != 26:
        raise ValueError("unexpected OpenThoughts metadata split")
    tokenizer = Tokenizer.from_file(str(inputs / "tokenizer.json"))
    total = sum(len(tokenizer.encode(row[field], add_special_tokens=False).ids)
                for row in science for field in fields)
    if answer.read_text().rstrip("\n") != str(total):
        raise ValueError("answer differs from independent token count")
    return total


if __name__ == "__main__":
    print(verify())
