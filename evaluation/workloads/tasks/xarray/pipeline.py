"""Exact outcomes of two read-only Xarray inspections using pipefail."""
GRAPH = "d0fa8ee6b9388ec9a4bf2b34502390ae49463857c0c47e0ff8488e0a54025e54"
REVISED = "9592ce0b87a34a58baf84c25a7d7663f71d516a6a07c4bfa27053ae1198a15ec"

POLICY = dict(
    branch="b0p2", operation=4,
    command_sha256="a93dd72cce6d1b89919c201bf89f9c5eefce2486543a6c02ef1cdbcf76e3631e",
    op_sha256="437a4ea4681aaabba22245a430e79996cab5d0576d64a2bd84b21941716bb8d8",
    observations=[
        # awk receives SIGPIPE, or finishes before head closes and reaches grep.
        dict(status=141, feedback="8f3e97e73e903189a1c8f02986455f3a2653e50308e679b02d557afda35b403e"),
        dict(status=2, feedback="62247b17f90ed392e2ae66a3020d9e6e5495bb9ccc400176be8ade29682166f5"),
    ],
)


TV = "0ed2c81e1f37691b50a389d41b66b16afdb7aa4b077daffe315511d521ea8708"
TV_POLICY = dict(
    branch="n1", operation=14,
    command_sha256="bd1e57ddf7b44c922c922d7f762eb69312d94bb847181f4a92fde91b3d8cf5ce",
    op_sha256="0a7888c276ae5b4459bc44b78332410d000fd22e49fe8b15a532fceda72f033e",
    observations=[
        # git show can finish before head closes. Both complete streams and the
        # persistent shell state are identical, only the final exit code differs.
        dict(status=141, feedback="ccdbfc8201c337a180738f25b7e4c389221a5f0d6bd5eb6823541a826d5e8cb9"),
        dict(status=0, feedback="658846afd06b38b52f92d37d7f6047e0a97f866f4b84902736eef08b53b62438"),
    ],
)


def applies(digest):
    return digest in (REVISED, TV)
