import pytest

from tests.helpers import (
    create_branch,
    create_sku,
    on_hand,
    receipt,
    register_and_login,
)
from tests.test_branch_scope import _register, _user_id

pytestmark = pytest.mark.asyncio


async def _manager(client, admin, branch, email="mia@example.com"):
    """A second user, manager of ``branch``: someone other than the counter."""
    headers = await _register(client, email, "Mia Manager")
    user_id = await _user_id(client, admin, email)
    assigned = await client.put(
        f"/auth/users/{user_id}/branches",
        json={"branch_ids": [branch], "roles": {branch: "manager"}},
        headers=admin,
    )
    assert assigned.status_code == 200, assigned.text
    return headers


async def _count(client, headers, blind=False):
    branch, location = await create_branch(client, headers)
    sku = await create_sku(client, headers)
    assert (
        await receipt(client, headers, branch, location, sku, 10)
    ).status_code == 201
    created = await client.post(
        "/stock/inventory-counts",
        json={"branch_id": branch, "location_id": location, "blind": blind},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return branch, sku, created.json()


async def _fill_close(client, headers, count_id, sku, qty):
    base = f"/stock/inventory-counts/{count_id}"
    r = await client.patch(
        f"{base}/lines",
        json={"lines": [{"sku_id": sku, "counted_qty": qty}]},
        headers=headers,
    )
    assert r.status_code == 200
    assert (await client.post(f"{base}/close", headers=headers)).status_code == 200
    return base


async def test_blind_count_hides_expected_qty_until_closed(client):
    headers = await register_and_login(client)
    _, sku, count = await _count(client, headers, blind=True)
    assert count["blind"] is True
    assert count["lines"][0]["system_qty"] is None
    assert count["lines"][0]["diff_qty"] is None

    base = await _fill_close(client, headers, count["id"], sku, 8)
    closed = (await client.get(base, headers=headers)).json()
    assert closed["lines"][0]["system_qty"] == 10
    assert closed["lines"][0]["diff_qty"] == -2


async def test_divergent_count_cannot_post_without_approval(client):
    headers = await register_and_login(client)
    branch, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 8)

    blocked = await client.post(f"{base}/post", headers=headers)
    assert blocked.status_code == 422
    assert await on_hand(client, headers, branch, sku) == 10

    manager = await _manager(client, headers, branch)
    approved = await client.post(f"{base}/approve", headers=manager)
    assert approved.status_code == 200 and approved.json()["approved_at"]
    assert (await client.post(f"{base}/post", headers=headers)).status_code == 200
    assert await on_hand(client, headers, branch, sku) == 8


async def test_matching_count_posts_without_approval(client):
    headers = await register_and_login(client)
    _, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 10)
    assert (await client.post(f"{base}/post", headers=headers)).status_code == 200


async def test_recount_reopens_divergent_lines_and_drops_approval(client):
    headers = await register_and_login(client)
    branch, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 8)
    manager = await _manager(client, headers, branch)
    assert (await client.post(f"{base}/approve", headers=manager)).status_code == 200

    reopened = await client.post(f"{base}/recount", json={}, headers=headers)
    assert reopened.status_code == 200
    body = reopened.json()
    assert body["status"] == "OPEN" and body["approved_at"] is None
    assert body["lines"][0]["counted_qty"] is None

    await client.patch(
        f"{base}/lines",
        json={"lines": [{"sku_id": sku, "counted_qty": 10}]},
        headers=headers,
    )
    await client.post(f"{base}/close", headers=headers)
    assert (await client.post(f"{base}/post", headers=headers)).status_code == 200
    assert await on_hand(client, headers, branch, sku) == 10

    nothing = await client.post(f"{base}/recount", json={}, headers=headers)
    assert nothing.status_code == 422


async def test_approve_needs_a_closed_count(client):
    headers = await register_and_login(client)
    _, _, count = await _count(client, headers)
    r = await client.post(
        f"/stock/inventory-counts/{count['id']}/approve", headers=headers
    )
    assert r.status_code == 422


async def test_counter_cannot_approve_their_own_count(client):
    headers = await register_and_login(client)
    branch, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 8)

    refused = await client.post(f"{base}/approve", headers=headers)
    assert refused.status_code == 403
    assert "segregation of duties" in refused.json()["error"]["message"]
    after = (await client.get(base, headers=headers)).json()
    assert after["approved_at"] is None and after["approved_by"] is None

    manager = await _manager(client, headers, branch)
    assert (await client.post(f"{base}/approve", headers=manager)).status_code == 200


async def test_closer_cannot_approve_even_if_someone_else_counted(client):
    admin = await register_and_login(client)
    branch, sku, count = await _count(client, admin)
    base = f"/stock/inventory-counts/{count['id']}"
    r = await client.patch(
        f"{base}/lines",
        json={"lines": [{"sku_id": sku, "counted_qty": 8}]},
        headers=admin,
    )
    assert r.status_code == 200
    manager = await _manager(client, admin, branch)
    closed = await client.post(f"{base}/close", headers=manager)
    assert closed.status_code == 200 and closed.json()["closed_by"] is not None

    assert (await client.post(f"{base}/approve", headers=manager)).status_code == 403
    assert (await client.post(f"{base}/approve", headers=admin)).status_code == 403


async def test_recount_after_approval_revokes_it_in_the_audit_trail(client):
    headers = await register_and_login(client)
    branch, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 8)
    manager = await _manager(client, headers, branch)
    approved = (await client.post(f"{base}/approve", headers=manager)).json()

    reopened = await client.post(f"{base}/recount", json={}, headers=headers)
    assert reopened.status_code == 200
    assert reopened.json()["approved_by"] is None

    logs = await client.get(
        "/admin/audit-logs?action=stock.inventory.recount", headers=headers
    )
    assert logs.status_code == 200, logs.text
    entry = logs.json()["items"][0]
    assert entry["before_json"]["approval"]["approved_by"] == approved["approved_by"]
    assert entry["after_json"]["approval_revoked"] is True
    assert entry["after_json"]["approval"] is None


async def test_recount_without_approval_is_not_reported_as_revoked(client):
    headers = await register_and_login(client)
    _, sku, count = await _count(client, headers)
    base = await _fill_close(client, headers, count["id"], sku, 8)
    assert (
        await client.post(f"{base}/recount", json={}, headers=headers)
    ).status_code == 200
    logs = await client.get(
        "/admin/audit-logs?action=stock.inventory.recount", headers=headers
    )
    entry = logs.json()["items"][0]
    assert entry["before_json"]["approval"] is None
    assert entry["after_json"]["approval_revoked"] is False


async def test_blind_count_is_hidden_in_every_response_while_open(client):
    headers = await register_and_login(client)
    branch, sku, count = await _count(client, headers, blind=True)
    base = f"/stock/inventory-counts/{count['id']}"

    patched = await client.patch(
        f"{base}/lines",
        json={"lines": [{"sku_id": sku, "counted_qty": 8}]},
        headers=headers,
    )
    detail = await client.get(base, headers=headers)
    listed = await client.get(
        f"/stock/inventory-counts?branch_id={branch}", headers=headers
    )
    assert listed.status_code == 200, listed.text
    listed_count = next(c for c in listed.json()["items"] if c["id"] == count["id"])
    for body in (patched.json(), detail.json(), listed_count):
        assert body["lines"][0]["counted_qty"] == 8
        assert body["lines"][0]["system_qty"] is None
        assert body["lines"][0]["diff_qty"] is None

    await client.post(f"{base}/close", headers=headers)
    reopened = await client.post(f"{base}/recount", json={}, headers=headers)
    assert reopened.json()["lines"][0]["system_qty"] is None
