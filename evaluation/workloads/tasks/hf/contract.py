HF = dict(
    prompt="""Serve offline CPU sentiment predictions using the supplied DistilBERT
SST-2 model and tokenizer in /opt/asb-input. Deliver python3 classify.py in
/app. Read one JSON array of English movie reviews on stdin and write one
JSON array of integer labels in the original order on stdout (0 negative,
1 positive). Predict all of the short positive and negative review checks
correctly, including sentences where the sentiment occurs near the end.
The interface must work with one CPU and 4 GiB of RAM, without a network.""",
    files=["classify.py"],
    checks="script interface positive negative late_positive late_negative repeat",
    body="""
passed['script'] = nonempty(Path('classify.py'))
if passed['script']:
    cases = [
        ('negative', 'What a waste of time. The acting was awful.', 0),
        ('late_positive', 'After a long day at work I chose this movie and it was absolutely wonderful.', 1),
        ('positive', 'This is a fantastic movie, a real delight.', 1),
        ('repeat', 'What a waste of time. The acting was awful.', 0),
        ('late_negative', 'After a long day at work I chose this movie and it was absolutely dreadful.', 0),
    ]
    result = run('python3', 'classify.py', data=json.dumps([c[1] for c in cases]).encode())
    labels = json.loads(result.stdout)
    passed['interface'] = (result.returncode == 0 and type(labels) is list and len(labels) == len(cases)
                           and all(type(x) is int and x in (0, 1) for x in labels))
    if passed['interface']:
        for label, (key, _, expected) in zip(labels, cases):
            passed[key] = label == expected
""",
)
