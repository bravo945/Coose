import html
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from coose import accounts, admin, game, maps, rounds, stories
from coose.cli import run_console
from coose.narrator import (AuthorResult, ClaudeNarrator, NewCharacter, NewPlace, Scene, WitnessReport, describe_others,
                            load_premise, read_part)
from coose.web.app import create_app

REGION = """
name: Region
cell: 1 km
walking_speed: 3 km/h
grid: |
  DD...|....H
  DD...|.....
  .....|.....
  .....|.....
legend:
  D: {name: Drastead, what: The last town.}
  H: Harbour
  "|": {name: River, barrier: true}
"""

GATE = """
name: Gate area
cell: 10 m
inside: Drastead
grid: |
  ####G####
  .........
  .........
  ..M......
legend:
  "#": {name: Town wall, barrier: true}
  G: {name: Drastead gate, what: Two guards watch from above.}
  M: Market
"""


def place(name, description="", position=""):
    return NewPlace(name=name, description=description, position=position)


@pytest.fixture
def mapped(story_dir):
    folder = story_dir / "Premise" / "Maps"
    (folder / "region.yaml").write_text(REGION, encoding="utf-8")
    (folder / "gate.yaml").write_text(GATE, encoding="utf-8")
    return story_dir


@pytest.fixture
def sconn(mapped):
    c = stories.open_story_db(stories.load_story(mapped))
    yield c
    c.close()


@pytest.fixture
def atlas(mapped, sconn):
    return maps.atlas(mapped, sconn)


def person(sconn, name, location):
    return game.create_ai_character(sconn, game.Settings.from_dict({}), name=name, description="Someone.",
                                    location=location)


def at(atlas, text, **kwargs):
    point = atlas.resolve(text, **kwargs)
    return point and (point.map, point.x, point.y, point.rough)


# --- Map files ---

@pytest.mark.parametrize("change, problem", [
    (("cell: 1 km", "cell: big"), "'cell'"),
    (("cell: 1 km", ""), "'cell'"),
    (("  H: Harbour\n", ""), "symbols the legend doesn't explain: H"),
    (("H: Harbour", "X: Harbour"), "'X' (Harbour) is in the legend but not on the grid"),
    (("H: Harbour", "H: Drastead"), "both named 'Drastead'"),
    (("H: Harbour", "HH: Harbour"), "single character"),
    (("walking_speed: 3 km/h", "walking_speed: slow"), "walking_speed"),
    (("legend:", "legend: ["), "not valid YAML"),
])
def test_a_broken_map_is_reported_and_left_out(story_dir, change, problem):
    (story_dir / "Premise" / "Maps" / "region.yaml").write_text(REGION.replace(*change), encoding="utf-8")
    found, problems = maps.load_maps(story_dir)
    assert found == [] and len(problems) == 1 and problem in problems[0]
    assert stories.load_story(story_dir).problems == problems


def test_a_map_inside_nowhere_or_inside_itself_is_reported(mapped):
    gate = mapped / "Premise" / "Maps" / "gate.yaml"
    gate.write_text(GATE.replace("inside: Drastead", "inside: Atlantis"), encoding="utf-8")
    assert "'Atlantis', which isn't a place" in maps.load_maps(mapped)[1][0]
    gate.write_text(GATE, encoding="utf-8")
    (mapped / "Premise" / "Maps" / "region.yaml").write_text(
        REGION.replace("cell: 1 km", "cell: 1 km\ninside: Market"), encoding="utf-8")
    assert "ends up inside itself" in maps.load_maps(mapped)[1][0]


def test_the_template_has_no_maps_and_its_example_works(story_dir):
    readme = (story_dir / "Premise" / "Maps" / "README.md").read_text(encoding="utf-8")
    assert maps.load_maps(story_dir) == ([], [])
    example = readme.split("```yaml\n")[1].split("```")[0].replace("inside: Saltmarsh", "#")
    (story_dir / "Premise" / "Maps" / "x.yaml").write_text(example, encoding="utf-8")
    found, problems = maps.load_maps(story_dir)
    assert problems == [] and [p.name for p in found[0].places][-1] == "The sea"


def test_maps_stay_out_of_the_premise_text(mapped):
    assert "Maps" not in load_premise(mapped)


# --- Measuring ---

def test_words_become_points(atlas):
    assert at(atlas, "Drastead gate") == ("Gate area", 4, 0, False)
    assert at(atlas, "at the Market") == ("Gate area", 2, 3, False)
    assert at(atlas, "Behind a stall in the market") == ("Gate area", 2, 3, True)
    assert at(atlas, "Somewhere else entirely") is None
    assert at(atlas, "20 m south of Drastead gate") == ("Gate area", 4, 2.5, False)
    # From the edge of a large place, not its middle, and in any length unit.
    assert at(atlas, "500 metres east of Drastead") == ("Region", 2.0, 0, False)
    assert at(atlas, "just south of Drastead gate") == ("Gate area", 4, 1.0, False)


def test_a_distance_without_a_direction_keeps_to_the_side_they_were_on(atlas):
    south = atlas.resolve("10 m south of Drastead gate")
    away = atlas.resolve("An old van, about 200 metres from Drastead's gate", origin=south)
    assert atlas.between(atlas.resolve("Drastead gate"), away).startswith("roughly 200 m south")
    assert away.map == "Gate area" and away.x == 4 and away.y == pytest.approx(20.5, abs=.01) and away.rough
    assert atlas.resolve("50 m from Nowhere", origin=south) is None


def test_distance_direction_and_walking_time(atlas):
    drastead, harbour = atlas.resolve("Drastead"), atlas.resolve("Harbour")
    assert atlas.between(drastead, harbour) == "about 10 km east, 3.5 hours on foot, on the other side of River"
    assert atlas.between(harbour, drastead).startswith("about 10 km west")
    gate, market = atlas.resolve("Drastead gate"), atlas.resolve("Market")
    assert atlas.between(gate, market) == "about 36 m south-west, under a minute on foot"
    assert atlas.between(gate, gate) == "at the same spot"


def test_people_on_different_maps_are_measured_on_the_one_they_share(atlas):
    gate, harbour = atlas.resolve("Drastead gate"), atlas.resolve("Harbour")
    assert atlas.between(gate, harbour).startswith("about 10 km east")
    assert atlas.between(gate, atlas.resolve("Drastead")) == "somewhere in the same place (Drastead)"


def test_surroundings_are_listed_nearest_first_then_from_the_larger_map(atlas):
    lines = atlas.around(atlas.resolve("Drastead gate"))
    assert lines[0] == 'On the map "Gate area":'
    assert lines[1] == "- Drastead gate: right here. Two guards watch from above."
    assert [l.split(":")[0] for l in lines[2:4]] == ["- Town wall", "- Market"]
    assert lines[4] == 'On the larger map "Region", measured from Drastead:'
    assert any(l.startswith("- Harbour: about 9.5 km east") for l in lines)


def test_a_map_can_use_a_unit_nobody_walks():
    m = maps.parse_map({"cell": "3 light-years", "grid": "S...T", "legend": {"S": "Sol", "T": "Tau"}}, "Galaxy")
    a = maps.Atlas([m])
    assert a.between(a.resolve("Sol"), a.resolve("Tau")) == "about 12 light-years east"
    assert a.resolve("3 light-years east of Sol").x == 1.5
    assert a.resolve("200 m east of Sol").x == 0  # too little to show on this map


# --- Where characters are ---

def test_characters_are_placed_by_their_location_until_given_a_point(sconn, atlas):
    guard, mara = person(sconn, "Guard", "Drastead gate"), person(sconn, "Mara", "By the old van")
    points = maps.locate(atlas, [guard, mara])
    assert atlas.describe(points[guard.id]) == "Drastead gate" and mara.id not in points

    maps.set_position(sconn, atlas, mara.id, atlas.resolve("200 m south of Drastead gate"))
    friend = person(sconn, "Friend", "by the old van")  # the same words, so the same spot
    points = maps.locate(atlas, [game.get_character(sconn, mara.id), friend])
    assert points[mara.id] == points[friend.id] and points[mara.id].y == 20.5

    # A location set elsewhere (a round change, an admin) wins over the older point.
    sconn.execute("UPDATE characters SET location = 'Market' WHERE id = ?", (mara.id,))
    assert atlas.describe(maps.locate(atlas, [game.get_character(sconn, mara.id)])[mara.id]) == "Market"
    # One the maps don't know leaves the last point, marked as rough.
    sconn.execute("UPDATE characters SET location = 'A cellar' WHERE id = ?", (mara.id,))
    last = maps.locate(atlas, [game.get_character(sconn, mara.id)])[mara.id]
    assert last.rough and last.y == 20.5


def test_places_the_narrator_marks_stay_put(mapped, sconn, atlas):
    mara = person(sconn, "Mara", "Drastead gate")
    before = maps.locate(atlas, [mara])[mara.id]
    maps.apply_move(sconn, atlas, mara.id, before, "at the delivery van",
                    [place("Delivery van", "Nose-down in a ditch.", "200 m south of Drastead gate"),
                     place("Market", "A second market.", "50 m north of Drastead gate")])
    again = maps.atlas(mapped, sconn)
    assert [p.name for p in again.marked["Gate area"]] == ["Delivery van"]  # the market was already there
    assert again.describe(maps.locate(again, [game.get_character(sconn, mara.id)])[mara.id]) == "Delivery van"
    assert "- Delivery van: about 200 m south" in "\n".join(again.around(before))

    # A place with no position of its own is where the character ends up.
    maps.apply_move(sconn, again, mara.id, before, "100 m south of Drastead gate", [place("Cellar")])
    assert again.describe(again.resolve("Cellar")) == "Cellar" and again.resolve("Cellar").y == 10.5
    # Words no map can place change nothing.
    maps.apply_move(sconn, again, mara.id, before, "on the moon", [])
    assert maps.locate(again, [game.get_character(sconn, mara.id)])[mara.id].y == 10.5


def test_points_are_worked_out_again_when_the_grid_is_resized(mapped, sconn, atlas):
    mara = person(sconn, "Mara", "Drastead gate")
    maps.set_position(sconn, atlas, mara.id, atlas.resolve("20 m south of Drastead gate"))
    maps.mark(sconn, atlas, "Van", "", atlas.resolve("20 m south of Drastead gate"))
    (mapped / "Premise" / "Maps" / "gate.yaml").write_text(
        GATE.replace("grid: |\n", "grid: |\n  .........\n  .........\n"), encoding="utf-8")
    again = maps.atlas(mapped, sconn)
    assert maps.locate(again, [game.get_character(sconn, mara.id)])[mara.id].y == 2  # at the gate again
    assert (again.resolve("Van").x, again.resolve("Van").y) == (4, 5)  # still beside the market


def test_rollback_undoes_moves_and_marked_places(mapped, sconn, atlas):
    mara = person(sconn, "Mara", "Drastead gate")
    rounds.snapshot(mapped, sconn, 2)
    maps.apply_move(sconn, atlas, mara.id, None, "Market", [place("Van", "", "20 m south of Market")])
    rounds.rollback(mapped, sconn, 2)
    again = maps.atlas(mapped, sconn)
    assert not again.marked and game.get_character(sconn, mara.id).position == {}


# --- Admins and the owner ---

def test_admin_commands(mapped, sconn, atlas):
    mara = person(sconn, "Mara", "Somewhere")
    assert "placed at: 100 m south of Drastead gate" in admin.run(sconn, mapped, "/place Mara: 100 m south of Drastead gate").reply
    assert maps.locate(atlas, [game.get_character(sconn, mara.id)])[mara.id].y == 10.5
    with pytest.raises(admin.CommandError, match="No place on the maps matches"):
        admin.run(sconn, mapped, "/place Mara: the moon")
    maps.mark(sconn, atlas, "Van", "", atlas.resolve("Market"))
    assert "Took van off" in admin.run(sconn, mapped, "/unmark van").reply
    with pytest.raises(admin.CommandError, match="Places drawn in a map file"):
        admin.run(sconn, mapped, "/unmark Market")


def test_coose_map_command(config, mapped):
    out, ok = run_console(config, "map demo")
    assert ok and "Gate area: 9 x 4 cells of 10 m, zooms into Drastead" in out
    out, ok = run_console(config, 'map demo "Drastead gate"')
    assert ok and "- Market: about 29 m south-west" in out


# --- In play ---

class FakeNarrator:
    def __init__(self):
        self.scenes, self.others, self.contexts = [], [], []
        self.move = {}

    def action(self, premise, scene, text, existing=None):
        self.scenes.append(scene)
        return AuthorResult(**{**dict(
            narration="You walk.", minutes_elapsed=3, location="", condition="", inventory_add=[], inventory_remove=[],
            learned=[], needs_met=[], alive=True, memory_add=[], new_characters=[]), **self.move})

    def witnesses(self, premise, scene, text, result, others):
        self.others.append(describe_others(others, scene.witness_distances))
        return [WitnessReport(name="Guard", narration="She walks off.", learned=[])]

    def round_change(self, premise, context):
        self.contexts.append(context)
        return SimpleNamespace(model_dump=lambda exclude: dict(
            title="", summary="", relevant_characters="", deaths="", world_state="", working_memory=[]), characters=[])


@pytest.fixture
def play(config, conn, mapped, sconn):
    accounts.create_account(conn, "nil", "correct horse")
    stories.run_story(conn, config.stories_dir, "demo")
    from coose import controls
    controls.add_admin(conn, "nil", "demo")
    narrator = FakeNarrator()
    client = TestClient(create_app(config, secret_key="s", narrator=narrator))
    client.post("/login", data={"username": "nil", "password": "correct horse"})
    person(sconn, "Guard", "Drastead gate")
    client.post("/characters/new", data={"name": "Mara", "description": "A scavenger.", "location": "Market"})
    return client, narrator


def act(client, text="I go."):
    client.post("/prompt", data={"kind": "action", "text": text})


def test_the_narrator_is_told_distances_and_moves_characters(play, sconn):
    client, narrator = play
    narrator.move = dict(location="A ditch", position="200 m south of Drastead gate",
                         new_places=[place("Delivery van", "In a ditch.")],
                         new_characters=[NewCharacter(name="Driver", description="Cold.", location="A ditch")])
    act(client)
    first = narrator.scenes[0].render()
    assert "Mara is at: Market." in first and "- Drastead gate: about 29 m north-east" in first
    assert "- Guard | at Drastead gate (about 36 m north-east, under a minute on foot)" in first
    assert "it began about 36 m south-west" in narrator.others[0] and "it ended about 200 m south" in narrator.others[0]

    narrator.move = {}
    act(client)
    second = narrator.scenes[1].render()
    assert "Mara is at: Delivery van." in second
    assert "- Guard | at Drastead gate (about 200 m north, 3 min on foot)" in second
    assert "- Driver | HERE with them" in second


def test_players_never_see_the_map_but_admins_do(play):
    client, narrator = play
    page = html.unescape(client.get("/").text)
    assert "Town wall" not in page and "Region" not in page
    page = html.unescape(client.get("/admin").text)
    assert "Town wall" in page and "zooms into Drastead" in page and "on the map: Market (Gate area)" in page


def test_a_round_change_reads_where_everyone_is(play):
    client, narrator = play
    client.post("/vote")
    assert 'Guard: Drastead gate, on the map "Gate area"' in narrator.contexts[0]


def test_stories_without_maps_get_no_map_section(config, conn, story_dir, sconn):
    for f in (story_dir / "Premise" / "Maps").glob("*.yaml"):
        f.unlink()
    accounts.create_account(conn, "nil", "correct horse")
    stories.run_story(conn, config.stories_dir, "demo")
    narrator = FakeNarrator()
    client = TestClient(create_app(config, secret_key="s", narrator=narrator))
    client.post("/login", data={"username": "nil", "password": "correct horse"})
    client.post("/characters/new", data={"name": "Mara", "description": "A scavenger.", "location": "Market"})
    narrator.move = dict(position="200 m south of Drastead gate", new_places=[place("Van")])
    act(client)
    client.post("/vote")
    assert "# Map" not in narrator.scenes[0].render() and "# Map" not in narrator.contexts[0]
    assert game.find_character_by_name(sconn, "Mara").position == {}


def test_a_reply_without_the_map_fields_is_still_read():
    result = read_part('{"narration": "You wait.", "minutes_elapsed": 1, "location": "", "condition": "", '
                       '"alive": true}', "author")
    assert result.position == "" and result.new_places == []


@pytest.mark.parametrize("drawn", [True, False])
def test_the_map_is_mentioned_again_beside_the_prompt_only_when_there_is_one(sconn, drawn):
    narrator = ClaudeNarrator("claude-haiku-5-5", "low", "KEY")
    asked = []

    def call(label, task, premise, content, part):
        asked.append(content[-1]["text"])
        return SimpleNamespace(answer="Yes.", outcome="success", reasoning="", draft="")

    narrator._call = call
    mara = person(sconn, "Mara", "Market")
    scene = Scene(story="Demo", world_time=datetime(2035, 1, 1), world_state="", working_memory=[], character=mara,
                  need_levels={}, recent=[], map="Mara is at: Market." if drawn else "")
    narrator.question("", scene, "How far is the gate?")
    narrator.action("", scene, "I walk to the gate.")
    assert ("Map section" in asked[0], "Map section" in asked[-1]) == (drawn, drawn)
