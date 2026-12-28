"""tools/ktd/resume.sh: a ktd container that has been set up once starts
its services only (no koha-create, no Zebra rebuild); a new one gets ktd's
run.sh as before.

Run against a scratch root with every outside command stubbed, so nothing
here touches Docker, Koha or this machine.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
yaml = pytest.importorskip("yaml")

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "ktd" / "resume.sh"
COMPOSE = SCRIPT.with_suffix(".yml")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _root(tmp_path, ready):
    root = tmp_path / "root"
    for d in ("etc", "kohadevbox", "var/run/koha/kohadev", "var/run/apache2", "var/log/koha/kohadev"):
        (root / d).mkdir(parents=True)
    (root / "etc/hosts").write_text("127.0.0.1 localhost\n")
    (root / "kohadevbox/run.sh").write_text('echo "full setup" >> "$BOOKRS_KTD_ROOT/calls"\n')
    (root / "var/run/koha/kohadev/plack.pid").write_text("123")
    (root / "var/run/apache2/apache2.pid").write_text("456")
    if ready:
        (root / "ktd_ready").write_text("")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for cmd in ("service", "hostname", "nc", "chown"):
        (stubs / cmd).write_text(f'#!/bin/bash\necho "{cmd} $*" >> "$BOOKRS_KTD_ROOT/calls"\n')
        (stubs / cmd).chmod(0o755)
    # id: the instance user exists only if a setup got as far as koha-create.
    (stubs / "id").write_text('#!/bin/bash\n[ -e "$BOOKRS_KTD_ROOT/user_exists" ]\n')
    (stubs / "id").chmod(0o755)
    return root, stubs


def _run(root, stubs):
    env = {**os.environ, "BOOKRS_KTD_ROOT": str(root), "BOOKRS_KTD_WAIT": "true",
           "PATH": f"{stubs}:{os.environ['PATH']}", "KOHA_INSTANCE": "kohadev",
           "KOHA_OPAC_PREFIX": "", "KOHA_OPAC_SUFFIX": "", "KOHA_DOMAIN": ".myDNSname.org",
           "KOHA_INTRANET_PREFIX": "", "KOHA_INTRANET_SUFFIX": "-intra"}
    out = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return (root / "calls").read_text().splitlines(), out.stdout


def test_a_new_container_gets_the_full_setup(tmp_path):
    root, stubs = _root(tmp_path, ready=False)
    calls, out = _run(root, stubs)
    assert calls == ["full setup"]
    assert "running ktd's run.sh" in out


def test_an_unfinished_setup_is_reported_not_retried(tmp_path):
    root, stubs = _root(tmp_path, ready=False)
    (root / "user_exists").write_text("")
    (root / "calls").write_text("")
    calls, out = _run(root, stubs)
    assert calls == [] and "unfinished setup" in out and "docker rm -f kohadev-koha-1" in out


def test_a_container_set_up_before_starts_its_services_only(tmp_path):
    root, stubs = _root(tmp_path, ready=True)
    calls, out = _run(root, stubs)
    assert "full setup" not in calls
    services = [c for c in calls if c.startswith("service ")]
    assert services == ["service koha-common start", "service apache2 start",
                        "service rabbitmq-server start"]
    assert calls.index("nc -z db 3306") < calls.index("service koha-common start")
    assert "chown -R kohadev-koha:kohadev-koha " + str(root / "var/log/koha/kohadev") in calls
    assert not (root / "var/run/koha/kohadev/plack.pid").exists()
    assert not (root / "var/run/apache2/apache2.pid").exists()
    assert (root / "ktd_ready").exists() and "resumed" in out
    hosts = (root / "etc/hosts").read_text().splitlines()
    assert "127.0.0.1 kohadevbox" in hosts
    assert "127.0.0.1    kohadev.myDNSname.org kohadev-intra.myDNSname.org" in hosts
    # A second start adds nothing twice.
    _run(root, stubs)
    assert (root / "etc/hosts").read_text().splitlines() == hosts


def test_the_compose_file_starts_koha_with_the_script_and_restarts_it():
    c = yaml.safe_load(COMPOSE.read_text())["services"]
    assert c["koha"]["command"] == ["/bin/bash", "/bookrs/ktd-resume.sh"]
    assert c["koha"]["volumes"] == [
        "${BOOKRS_DIR:?set BOOKRS_DIR to the BookRS-Platform folder}/tools/ktd/resume.sh:/bookrs/ktd-resume.sh:ro"]
    assert c["koha"]["restart"] == c["memcached"]["restart"] == "unless-stopped"
