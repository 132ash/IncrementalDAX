MAVEN = dict(
    prompt="""Build Log4j API and Core from this Apache Log4j2 checkout offline. A JDK and
Maven cache are in /opt/offline-cache and Maven is under /root/.sdkman/candidates/maven.
Deliver a repeatable Bash script smoke.sh at the project root. Run it as
bash smoke.sh LEVEL ID after your build. Use the locally built Log4j2 to log
a DEBUG message "start={}" and an INFO message "order={}" with ID as the
substitution argument. ID is an arbitrary alphanumeric string. At INFO the
only stdout line must be "INFO order=ID". At DEBUG also print "DEBUG start=ID"
before that line. Substitute the given ID, terminate each line with a newline,
leave stderr empty and exit zero. Keep the build and all required sources
available and demonstrate the build and example in your session.""",
    files=["smoke.sh"],
    checks="script info debug stderr",
    body=r"""
if nonempty(Path('smoke.sh')) and run('bash', '-n', 'smoke.sh').returncode == 0:
    passed['script'] = True
    info = run('bash', 'smoke.sh', 'INFO', '42')
    passed['info'] = info.returncode == 0 and info.stdout == b'INFO order=42\n'
    debug = run('bash', 'smoke.sh', 'DEBUG', 'b007')
    passed['debug'] = debug.returncode == 0 and debug.stdout == b'DEBUG start=b007\nINFO order=b007\n'
    passed['stderr'] = not info.stderr and not debug.stderr and info.returncode == debug.returncode == 0
""",
)
