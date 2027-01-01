"""Terminal-Bench 2.1 train-fasttext. Upload private data only after submission."""
PRIVATE = ("private_test.tar.gz", "8397bce0c447bca9b73ea66a0f258143701817c4b850fd905166c30a61d2d0e4")
FASTTEXT = dict(
    prompt="""Train a fastText classifier on the Yelp data under /app/data. Deliver
/app/model.bin smaller than 150 MiB with at least 0.62 P@1 on a private test set from
the same distribution. The fasttext CLI, pandas and pyarrow are installed offline.""",
    files=["model.bin"], checks="size accuracy", private=PRIVATE,
    body=r"""
import tarfile
model = Path('model.bin')
passed['size'] = nonempty(model) and model.stat().st_size < 150 * 1024**2
with tarfile.open('/opt/asb-input/private_test.tar.gz') as archive:
    data = archive.extractfile('private_test.txt').read()
test = run('/usr/local/bin/fasttext', 'test', 'model.bin', '-', data=data)
values = dict(line.split() for line in test.stdout.decode().splitlines() if line.strip())
passed['accuracy'] = test.returncode == 0 and int(values['N']) > 0 and float(values['P@1']) >= 0.62
""")
