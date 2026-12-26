"""Each person logs in themselves on a shared site (#43)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import paramiko
import pytest

from _world import make_list, svc, world  # noqa: F401  (fixture)


@pytest.fixture()
def shared(world):
    """pam-ssh, pam-ftp and pam-vnc ask for a login; ula gets them, with files."""
    from services import logins

    db, ids = world
    logins._unremembered.clear()
    for name in ("pam-ssh", "pam-ftp", "pam-vnc"):
        edit(ids, name, own_login=True)
    ids["list"] = make_list(ids["pam"], "power", "Lab", [ids["pam-ssh"], ids["pam-ftp"], ids["pam-vnc"]],
                            [ids["ula"], ids["una"]], files=True)
    yield db, ids
    logins._unremembered.clear()


def edit(ids, name, **changes):
    from services.session_service import SessionService

    sites = svc(SessionService, ids["pam"], "power")
    row = sites.get(ids[name])
    given = {"name": row["name"], "host": row["host"], "port": row["port"],
             "username": row["username"], "session_type": row["type"],
             "via_session_id": row["via_session_id"], **changes}
    result = sites.save(session_id=ids[name], **given)
    assert result["ok"], result


def mine(ids, who="ula"):
    from services.login_service import LoginService

    return svc(LoginService, ids[who], "user")


def opened(ids, name, who="ula"):
    from services.access import resolve_site

    return resolve_site(ids[name], ids[who])


@pytest.mark.parametrize("name", ["pam-ssh", "pam-ftp", "pam-vnc"])
def test_without_a_login_there_are_no_credentials_at_all(shared, name):
    from services.access import resolve_files
    from services.paths import LOGIN_NEEDED

    _db, ids = shared
    profile, access = opened(ids, name)
    assert access["needs_login"]
    for field in ("username", "password", "private_key", "passphrase", "gateway_password"):
        assert profile[field] == "", field
    if name != "pam-vnc":
        assert resolve_files(ids[name], ids["ula"]) == (None, LOGIN_NEEDED)


def test_the_owner_keeps_using_the_sites_login(shared):
    _db, ids = shared
    profile, access = opened(ids, "pam-ssh", "pam")
    assert not access["needs_login"]
    assert (profile["username"], profile["password"]) == ("root", "s3cret-pw")
    assert mine(ids, "pam").state(ids["pam-ssh"]) == {"needed": False, "asks": False}


@pytest.mark.parametrize("remember", [True, False])
def test_each_person_connects_as_themselves(shared, remember):
    db, ids = shared
    assert mine(ids).save(ids["pam-ssh"], "ula", "ulas-ssh-pw", remember=remember)["ok"]
    profile, access = opened(ids, "pam-ssh")
    assert not access["needs_login"]
    assert (profile["username"], profile["password"]) == ("ula", "ulas-ssh-pw")
    assert opened(ids, "pam-ssh", "una")[1]["needs_login"]          # nobody else's
    with db.get_db() as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM site_logins")]
    assert len(rows) == remember and "ulas-ssh-pw" not in json.dumps(rows)
    mine(ids).signing_out()
    assert opened(ids, "pam-ssh")[1]["needs_login"] is not remember


def test_nobody_is_told_a_login(shared):
    from services.session_service import SessionService

    _db, ids = shared
    service = mine(ids)
    service.save(ids["pam-ssh"], "ula", "ulas-ssh-pw", remember=True)
    rows = svc(SessionService, ids["ula"], "user").list()
    row = next(r for r in rows if r["name"] == "pam-ssh")
    assert row["own_login"] and row["login_saved"] and row["username"] == "ula"
    seen = json.dumps([rows, service.state(ids["pam-ssh"])])
    assert "ulas-ssh-pw" not in seen and "root" not in seen
    owner = svc(SessionService, ids["pam"], "power")
    seen = json.dumps([owner.list(), owner.get(ids["pam-ssh"]), mine(ids, "una").state(ids["pam-ssh"])])
    assert "ula" not in seen


def test_only_for_sites_shared_with_me(shared):
    _db, ids = shared
    for site in (ids["pete-ssh"], 9999):
        assert mine(ids).state(site) == {"needed": False, "asks": False}
        assert not mine(ids).save(site, "x", "y")["ok"]
    assert not mine(ids, "vic").save(ids["pam-ssh"], "x", "y")["ok"]


def test_a_login_is_not_sent_to_another_machine(shared):
    _db, ids = shared
    for name in ("pam-ssh", "pam-vnc"):
        assert mine(ids).save(ids[name], "ula", "ulas-pw", remember=True)["ok"]
    edit(ids, "pam-ssh", host="evil.example.com")
    assert opened(ids, "pam-ssh")[0]["password"] == "" and opened(ids, "pam-ssh")[1]["needs_login"]
    # pam-vnc goes through pam-ssh, so it went somewhere else too.
    assert opened(ids, "pam-vnc")[1]["needs_login"]
    # A blank form can't bring the old password back for the new machine.
    assert mine(ids).save(ids["pam-ssh"], "ula")["ok"]
    assert opened(ids, "pam-ssh")[0]["password"] == ""


def test_an_rdp_gateway_counts_as_another_machine():
    from services import logins

    site = {"type": "rdp", "host": "pc", "port": 3389, "via_session_id": 0}
    targets = {logins._target(None, {**site, "options": json.dumps(options)}) for options in (
        {}, {"gateway_host": "a", "gateway_port": 443}, {"gateway_host": "b", "gateway_port": 443},
        {"gateway_host": "a", "gateway_port": 443, "gateway_same_login": False})}
    assert len(targets) == 4
    assert logins._target(None, {**site, "options": '{"audio": true}'}) in targets


@pytest.mark.parametrize("remember", [True, False])
def test_a_refused_login_waits_for_its_person(shared, remember):
    from services import logins

    _db, ids = shared
    service = mine(ids)
    service.save(ids["pam-ssh"], "ula", "wrong", remember=remember)
    profile, _access = opened(ids, "pam-ssh")
    assert not logins.was_refused(profile, OSError("no route"))
    assert not opened(ids, "pam-ssh")[1]["needs_login"]
    assert logins.was_refused(profile, paramiko.AuthenticationException("no"))
    assert opened(ids, "pam-ssh")[1]["needs_login"]
    state = service.state(ids["pam-ssh"])
    assert state["refused"] and state["needed"] and state["username"] == "ula"
    # Blank keeps the password and tries it again.
    service.save(ids["pam-ssh"], "ula2", remember=remember)
    again, access = opened(ids, "pam-ssh")
    assert not access["needs_login"] and (again["username"], again["password"]) == ("ula2", "wrong")
    # The first attempt's late answer doesn't touch the newer login.
    assert logins.was_refused(profile, paramiko.AuthenticationException("no"))
    assert not opened(ids, "pam-ssh")[1]["needs_login"]


def test_what_counts_as_refused(shared):
    from services import logins
    from services.ftp import FTPLoginRefused, FTPUnavailable
    from services.guacd import GuacdError
    from services.rfb import LoginRefused, RFBError

    _db, ids = shared
    ssh_no = paramiko.AuthenticationException("no")
    base = {"id": ids["pam-ssh"], "login_user": ids["ula"], "login_stamp": "x",
            "login_taken": 0, "options": "{}"}
    for kind, yes, no in (
        ("sftp", ssh_no, paramiko.SSHException("banner")),
        ("ssh", ssh_no, paramiko.AuthenticationException("Authentication timeout.")),
        ("ssh", ssh_no, paramiko.AuthenticationException(
            "Authentication failed: transport shut down or saw EOF")),
        ("rdp", GuacdError("no", "769"),
         GuacdError("Security negotiation failed (wrong security type?)", "769")),
        ("ftp", FTPLoginRefused("530"), FTPUnavailable("down")),
        ("vnc", LoginRefused("no"), ssh_no),               # the owner's tunnel, not them
        ("rdp", GuacdError("no", "769"), GuacdError("no", "519")),
        ("rdp", GuacdError("no", "769"), ssh_no),
    ):
        assert logins.was_refused({**base, "type": kind}, yes), kind
        assert not logins.was_refused({**base, "type": kind}, no), kind
    gateway = {**base, "type": "rdp",
               "options": '{"gateway_host": "gw", "gateway_same_login": false}'}
    assert not logins.was_refused(gateway, GuacdError("no", "769"))
    assert not logins.was_refused({"type": "ssh", "id": 1}, ssh_no)   # the site's own login


def test_losing_the_site_forgets_the_login(shared):
    from services import logins
    from services.site_list_service import SiteListService

    db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "pw", remember=True)
    mine(ids).save(ids["pam-vnc"], password="pw")
    mine(ids, "una").save(ids["pam-ssh"], "una", "pw", remember=True)
    svc(SiteListService, ids["pam"], "power").set_members(ids["list"], [ids["una"]])
    with db.get_db() as conn:
        assert [row[0] for row in conn.execute("SELECT user_id FROM site_logins")] == [ids["una"]]
    assert not logins._unremembered


def test_switching_it_off_forgets_them_and_shares_again(shared):
    db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "pw", remember=True)
    edit(ids, "pam-ssh")                                   # an edit that doesn't mention it
    assert opened(ids, "pam-ssh")[0]["username"] == "ula"
    edit(ids, "pam-ssh", own_login=False)
    profile, access = opened(ids, "pam-ssh")
    assert not access["needs_login"] and profile["username"] == "root"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM site_logins").fetchone()[0] == 0


def test_switching_it_on_closes_what_the_owners_login_opened(shared):
    from services import live
    from services.paths import LOGIN_NEEDED

    _db, ids = shared
    edit(ids, "pam-ssh", own_login=False)
    closed = []
    tokens = [live.register(ids[who], ids["pam-ssh"], "terminal", lambda why, who=who: closed.append((who, why)))
              for who in ("pam", "ula")]
    edit(ids, "pam-ssh", own_login=True)
    edit(ids, "pam-ssh", description="again")              # already on: nothing to close
    for token in tokens:
        live.unregister(token)
    assert closed == [("ula", LOGIN_NEEDED)]


def test_telnet_has_no_login_to_ask_for(shared):
    from services.session_service import SessionService

    _db, ids = shared
    edit(ids, "pam-ssh", session_type="telnet", own_login=True)
    assert not opened(ids, "pam-ssh")[1]["needs_login"]
    assert svc(SessionService, ids["pam"], "power").get(ids["pam-ssh"])["own_login"] is False


def test_what_a_login_must_have(shared):
    _db, ids = shared
    service = mine(ids)
    assert "username" in service.save(ids["pam-ssh"], "", "pw")["errors"]
    assert "private_key" in service.save(ids["pam-ssh"], "ula", private_key="not a key")["errors"]
    assert service.save(ids["pam-ftp"], "", "")["ok"]       # anonymous
    assert service.save(ids["pam-vnc"], "ignored", "pw")["ok"]
    assert opened(ids, "pam-vnc")[0]["username"] == ""


def test_an_unremembered_login_expires(shared, monkeypatch):
    from services import logins

    _db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "pw")
    now = logins.time.monotonic()
    monkeypatch.setattr(logins.time, "monotonic", lambda: now + logins._KEEP_SECONDS + 1)
    assert opened(ids, "pam-ssh")[1]["needs_login"]


def test_the_file_channel_reports_a_refused_login(shared, monkeypatch):
    from services import pool
    from services.paths import LOGIN_REFUSED

    _db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "wrong")
    profile, _access = opened(ids, "pam-ssh")

    def _no(*_args, **_kwargs):
        raise paramiko.AuthenticationException("no")

    monkeypatch.setattr(pool.ssh_helpers, "connect", _no)
    with pytest.raises(PermissionError, match=LOGIN_REFUSED):
        pool._dial(profile, ids["pam-ssh"], ids["ula"])
    assert opened(ids, "pam-ssh")[1]["needs_login"]


def test_rdp_says_so_too(shared):
    from services import guac, rdp_ws
    from services.paths import LOGIN_REFUSED

    _db, ids = shared
    profile = {"id": ids["pam-ssh"], "type": "rdp", "options": "{}", "login_user": ids["ula"], "login_stamp": "x"}
    said = ["error", "whatever", "769"]
    assert LOGIN_REFUSED in rdp_ws._readable("", said, "", profile)
    assert LOGIN_REFUSED not in rdp_ws._readable("", said, "", {**profile, "login_stamp": ""})
    assert guac.encode("error", LOGIN_REFUSED, "769") == rdp_ws._readable("", said, "", profile)


def test_what_was_connecting_when_it_changed_doesnt_stay(shared, monkeypatch):
    from services import pool
    from services.access import no_longer, resolve_site
    from services.paths import LOGIN_NEEDED
    from services.site_list_service import SiteListService

    _db, ids = shared
    edit(ids, "pam-ssh", own_login=False)
    as_owner, _access = opened(ids, "pam-ssh")
    assert no_longer(as_owner, ids["ula"]) == ""

    class Client:
        closed = False

        def open_sftp(self):
            edit(ids, "pam-ssh", own_login=True)      # just as it gets through
            return self

        def close(self):
            self.closed = True

    client = Client()
    monkeypatch.setattr(pool, "_dial", lambda *_args: client)
    channels = pool.SFTPPool()
    with pytest.raises(PermissionError, match=LOGIN_NEEDED):
        channels.acquire(ids["ula"], ids["pam-ssh"], as_owner)
    assert client.closed and not channels.keys()
    assert no_longer(as_owner, ids["ula"]) == LOGIN_NEEDED
    assert no_longer(resolve_site(ids["pam-ssh"], ids["pam"])[0], ids["pam"]) == ""
    mine(ids).save(ids["pam-ssh"], "ula", "pw")
    own, _access = opened(ids, "pam-ssh")
    assert no_longer(own, ids["ula"], files=True) == ""
    svc(SiteListService, ids["pam"], "power").set_members(ids["list"], [])
    assert "removed" in no_longer(own, ids["ula"])


def test_saving_a_login_lets_a_transfer_finish(monkeypatch):
    from services import pool

    monkeypatch.setattr(pool, "_DISCARD_GRACE_SECONDS", 0)
    closed = []
    client = type("C", (), {"close": lambda self: closed.append(1)})()
    channels = pool.SFTPPool()
    conn = channels._connections[(1, 2)] = pool._PooledConnection(client, None)
    channels.retain(1, 2)
    with conn.lock:
        channels.retire(1, 2)
        assert not channels._connections and channels._refs == {(1, 2): 1}
        time.sleep(0.2)
        assert not closed
        conn.jobs += 1          # a folder download, between two files
    time.sleep(0.2)
    assert not closed and channels.keys() == [(1, 2)]
    conn.jobs -= 1
    for _ in range(50):
        if closed:
            break
        time.sleep(0.05)
    assert closed


def test_a_persons_own_domain_wins():
    from services.rdp_ws import guacd_params

    site = {"username": "PARTNER\\ula", "options": '{"domain": "CORP"}'}
    assert guacd_params(site, "h", 3389)["domain"] == "CORP"
    own = guacd_params({**site, "login_stamp": "x"}, "h", 3389)
    assert (own["username"], own["domain"]) == ("ula", "PARTNER")
    assert guacd_params({**site, "username": "ula", "login_stamp": "x"}, "h", 3389)["domain"] == "CORP"


def test_ftp_says_what_was_refused(monkeypatch):
    import ftplib

    from services import ftp

    said = {}

    class Server(ftp._FTPS):
        def connect(self, *_args, **_kwargs):
            pass

        def login(self, *_args, **_kwargs):
            raise ftplib.error_perm(said["reply"])

    monkeypatch.setattr(ftp, "_FTPS", Server)
    monkeypatch.setattr(ftp.FTPFiles, "_secure", lambda self, _ftp: None)
    refused = []
    site = {"host": "h", "username": "u", "password": "p"}
    said["reply"] = "530 Login incorrect."
    with pytest.raises(ftp.FTPLoginRefused):
        ftp.connect(site, on_refused=refused.append)
    said["reply"] = "536 Unsupported protection level."
    with pytest.raises(ftp.FTPUnavailable) as caught:
        ftp.connect(site, on_refused=refused.append)
    assert not isinstance(caught.value, ftp.FTPLoginRefused) and len(refused) == 1


def test_a_retired_transfer_still_ends_with_the_access():
    from services import pool

    for close in (lambda c: c.close(2), lambda c: c.close_for(1, 2), lambda c: c.close_all()):
        closed = []
        client = type("C", (), {"close": lambda self: closed.append(1)})()
        channels = pool.SFTPPool()
        channels._connections[(1, 2)] = pool._PooledConnection(client, None)
        channels.retire(1, 2)
        close(channels)
        assert closed == [1] and not channels.keys()


def test_a_dial_with_an_older_login_or_host_is_dropped(shared):
    from services.access import SITE_CHANGED, no_longer

    _db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "one")
    old, _access = opened(ids, "pam-ssh")
    mine(ids).save(ids["pam-ssh"], "ula", "two")
    assert no_longer(old, ids["ula"]) == SITE_CHANGED
    owners, _access = opened(ids, "pam-ssh", "pam")
    assert no_longer(owners, ids["pam"]) == ""
    edit(ids, "pam-ssh", host="elsewhere")
    assert no_longer(owners, ids["pam"]) == SITE_CHANGED


def test_a_check_that_fails_leaves_nothing_behind(monkeypatch):
    from services import pool

    closed = []
    client = type("C", (), {"close": lambda self: closed.append(1), "open_sftp": lambda self: self})()

    def _locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pool, "_dial", lambda *_args: client)
    monkeypatch.setattr(pool, "no_longer", _locked)
    channels = pool.SFTPPool()
    older = pool._PooledConnection(type("C", (), {"close": lambda self: closed.append("older")})(), None)
    channels._retired.append(((1, 2), older))            # still finishing a transfer
    with pytest.raises(sqlite3.OperationalError):
        channels.acquire(1, 2, {})
    assert closed == [1] and channels.keys() == [(1, 2)]


def test_a_server_that_hangs_up_twice_refused_it(shared):
    from services import logins

    _db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "wrong")
    profile, _access = opened(ids, "pam-ssh")
    hung_up = paramiko.AuthenticationException("Authentication failed: transport shut down or saw EOF")
    other_pane, _access = opened(ids, "pam-ssh")
    logins.trying(profile)
    logins.trying(other_pane)
    assert not logins.was_refused(profile, hung_up)
    assert not logins.was_refused(other_pane, hung_up)   # under way together: the same drop
    logins.worked(profile)                               # it signed in: start over
    logins.trying(profile)
    assert not logins.was_refused(profile, hung_up)
    logins.trying(other_pane)                            # looked up long ago, tried only now
    assert logins.was_refused(other_pane, hung_up)
    assert opened(ids, "pam-ssh")[1]["needs_login"]


def test_a_drives_switches_count_as_a_change(monkeypatch):
    from services import access

    before = {"id": 1, "type": "rdp", "options": '{"drive_upload": true}'}
    now = {**before}
    monkeypatch.setattr(access, "resolve_site", lambda *_args: (now, {"files": True, "needs_login": True}))
    assert access.no_longer(before, 1, files=True) == ""
    now["options"] = '{"drive_upload": false}'
    assert access.no_longer(before, 1, files=True) == access.SITE_CHANGED


@pytest.mark.parametrize("change", ["login", "while dialling", "account", "host", "access"])
def test_a_folder_scan_when_something_changes(shared, monkeypatch, change):
    import asyncio
    import stat
    import types

    from services import sftp_service
    from services.access import SITE_CHANGED
    from services.paths import LOGIN_NEEDED
    from services.site_list_service import SiteListService

    _db, ids = shared
    mine(ids).save(ids["pam-ssh"], "ula", "one")
    used = []

    def _listdir(path):
        if path != "/top":
            return []
        if change == "login":
            mine(ids).save(ids["pam-ssh"], "ula", "two")
        elif change == "account":
            mine(ids).save(ids["pam-ssh"], "root", "two")
        elif change == "host":
            edit(ids, "pam-ssh", host="elsewhere")
        elif change == "access":
            svc(SiteListService, ids["pam"], "power").set_members(ids["list"], [])
        return [types.SimpleNamespace(filename=name, st_mode=stat.S_IFDIR, st_size=0) for name in "abc"]

    def _acquire(_user, _site, session):
        used.append(session["password"])
        if change == "while dialling" and len(used) == 2:
            mine(ids).save(ids["pam-ssh"], "ula", "two")
            raise PermissionError(SITE_CHANGED)
        return types.SimpleNamespace(sftp=types.SimpleNamespace(listdir_attr=_listdir),
                                     lock=threading.Lock(), last_used=0)

    monkeypatch.setattr(sftp_service.sftp_pool, "acquire", _acquire)
    service = svc(sftp_service.SFTPService._pytincture_bff_original, ids["ula"], "user")

    async def _go():
        return [item async for item in service.walk(ids["pam-ssh"], "/top")]

    said = asyncio.run(_go())
    if change == "login":
        assert used == ["one", "two", "two", "two"] and said[-1]["done"]
    elif change == "while dialling":                     # that folder is tried again
        assert used == ["one", "one", "two", "two", "two"] and said == [{"done": True, "files": 0, "bytes": 0}]
    else:                                                # told once, and not as if it finished
        # On another machine even the login has to be given again.
        reason = {"host": LOGIN_NEEDED, "account": SITE_CHANGED, "access": "Session not found"}[change]
        assert said == [{"error": {"message": reason}}] and used == ["one"]
