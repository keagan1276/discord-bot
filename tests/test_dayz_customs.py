import time
import pytest
import dayz_customs


def layout():
    return {"Objects": [
        {"name": "Stone", "pos": [10, 20, 30], "ypr": [0, 0, 0], "scale": 1},
        {"name": "Wall", "pos": [12, 20, 30], "ypr": [90, 0, 0], "scale": 1},
    ]}


def test_validate_layout_rejects_missing_objects():
    with pytest.raises(ValueError):
        dayz_customs.validate_layout({"Objects": []})


def test_save_custom_and_active_object_offsets(tmp_path):
    path = tmp_path / "customs.json"
    custom = dayz_customs.save_custom(str(path), "1", "server", {
        "name": "Smithy", "category": "Builds", "layout": layout(),
        "prices": {"1": 100, "7": 500}, "permanent_price": 900, "mode": "both"
    })
    location = dayz_customs.record_firework(str(path), "1", "server", "Pirate", "guid",
        {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
    purchase = dayz_customs.purchase(str(path), "1", "server", "22", "guid",
        location["id"], custom["id"], "7", now=1000)
    assert purchase["expires_at"] == 1000 + 7 * 86400
    objects = dayz_customs.active_objects(str(path), "1", "server", now=1001)["Objects"]
    assert objects[0]["pos"] == [100.0, 5.0, 200.0]
    assert objects[1]["pos"] == [102.0, 5.0, 200.0]
    assert objects[0]["enableCEPersistency"] is False


def test_firework_location_is_owner_bound(tmp_path):
    path = tmp_path / "customs.json"
    custom = dayz_customs.save_custom(str(path), "1", "server", {
        "name": "Smithy", "category": "Builds", "layout": layout(),
        "prices": {"1": 100}, "mode": "rental"
    })
    location = dayz_customs.record_firework(str(path), "1", "server", "Pirate", "guid",
        {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
    with pytest.raises(ValueError):
        dayz_customs.purchase(str(path), "1", "server", "22", "other-guid",
            location["id"], custom["id"], "1", now=1001)


def test_expired_rental_is_not_spawned(tmp_path):
    path = tmp_path / "customs.json"
    custom = dayz_customs.save_custom(str(path), "1", "server", {
        "name": "Smithy", "category": "Builds", "layout": layout(),
        "prices": {"1": 100}, "mode": "rental"
    })
    location = dayz_customs.record_firework(str(path), "1", "server", "Pirate", "guid",
        {"x": 100, "y": 5, "z": 200}, recorded_at=1000)
    dayz_customs.purchase(str(path), "1", "server", "22", "guid",
        location["id"], custom["id"], "1", now=1000)
    assert dayz_customs.active_objects(str(path), "1", "server", now=1000 + 86401)["Objects"] == []
