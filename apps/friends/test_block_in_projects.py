"""Blocking someone you share projects with: hide the person, never the state of the work."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import access, envelope, project_assistant, project_notes, services
from . import project_services as projects
from .models import Friendship, SharedGoalMembership
from .test_pr6 import _edge, _profile, _tenant
from .test_task_links import app


@override_settings(PROJECTS_V2_TENANT_IDS="*", NBHD_DISABLE_BACKGROUND_THREADS=True)
class BlockCase(TestCase):
    """Aya looks after the garden with Ben and Cleo. Ben and Cleo never waved at each other."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b, cls.c = (_tenant("block_in_" + name) for name in ("aya", "ben", "cleo"))
        for person, name in ((cls.a, "aya"), (cls.b, "ben"), (cls.c, "cleo")):
            _profile(person, name)
        cls.edges = [_edge(cls.a, cls.b), _edge(cls.a, cls.c)]
        cls.goal = cls.project("Garden", cls.b, cls.c)

    @classmethod
    def project(cls, title, *others):
        edges = {cls.b: cls.edges[0], cls.c: cls.edges[1]}
        goal = services.create_mission(
            cls.a, cls.a.user, member_friendship_ids=[edges[p].pk for p in others], title=title
        )
        for person in others:
            services.join_mission(person, person.user, goal.pk)
        # Whoever is listed first joined first, and is next in line to look after it.
        for minute, person in enumerate(others):
            SharedGoalMembership.objects.filter(shared_goal=goal, tenant=person).update(
                joined_at=goal.created_at + timedelta(minutes=minute)
            )
        return goal

    def member(self, person, goal=None):
        return SharedGoalMembership.objects.get(shared_goal=goal or self.goal, tenant=person)

    def url(self, other, goal=None):
        goal = goal or self.goal
        return f"/api/v1/friends/missions/{goal.pk}/members/{self.member(other, goal).pk}/block/"

    def options(self, person, other, goal=None):
        response = app(person).get(self.url(other, goal))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def block(self, person, other, picks=(), *, goal=None, code=200):
        """``picks`` is ``[(project, choice)]``."""
        body = {"projects": [{"mission_id": str(goal.pk), "choice": choice} for goal, choice in picks]}
        response = app(person).post(self.url(other, goal), body, format="json")
        self.assertEqual(response.status_code, code, response.content)
        return response.json()

    def step(self, title, *holders, by=None):
        step = projects.create_step(by or self.a, (by or self.a).user, self.goal.pk, {"title": title})
        for person in holders:
            access.project_assignments(self.goal).create(
                step=step, membership=self.member(person), status="accepted", asked_by=self.a
            )
        return step

    def plan(self, person):
        return projects.get_plan(person, self.goal.pk)

    def names(self, person):
        return sorted(m["display_name"] for m in self.plan(person)["members"])


class BlockAnyoneTests(BlockCase):
    def test_blocks_a_crewmate_who_was_never_a_neighbor(self):
        answer = self.block(self.b, self.c)
        edge = Friendship.objects.get(pk=answer["friendship_id"])
        self.assertEqual((edge.status, edge.blocked_by_id, answer["status"]), ("blocked", self.b.pk, "blocked"))
        self.assertEqual([row["handle"] for row in services.blocked_list(self.b)], ["cleo"])
        self.assertEqual(services.blocked_list(self.c), [])
        # Both stay in the project unless the blocker says otherwise.
        self.assertEqual([self.member(p).status for p in (self.b, self.c)], ["active", "active"])
        with self.assertRaisesMessage(Exception, "No neighbor with that handle."):
            services.send_wave(self.c, self.c.user, "ben")
        # Again, as a phone does after a lost answer.
        self.assertEqual(self.block(self.b, self.c), answer)
        self.assertEqual(Friendship.objects.filter(status="blocked").count(), 1)

    def test_blocks_a_neighbor_on_the_edge_they_have(self):
        self.assertEqual(self.block(self.a, self.b)["friendship_id"], str(self.edges[0].pk))

    def test_only_people_in_the_project_can_be_reached(self):
        outsider = _tenant("block_in_outsider")
        for url in (self.url(self.c), self.url(self.b)):
            for verb in ("get", "post"):
                self.assertEqual(getattr(app(outsider), verb)(url).status_code, 404)
        self.assertEqual(app(self.b).post(self.url(self.b)).status_code, 404)  # not myself

    def test_each_side_keeps_their_own_block(self):
        edge_id = self.block(self.b, self.c)["friendship_id"]
        # Blocking back answers exactly as a first block would.
        self.assertEqual(self.block(self.c, self.b), {"friendship_id": edge_id, "status": "blocked"})
        first, second = services.blocked_list(self.b)[0], services.blocked_list(self.c)[0]
        self.assertEqual((first["handle"], second["handle"]), ("cleo", "ben"))
        self.assertNotEqual(first["blocked_at"], second["blocked_at"])
        # Ben lifts his: Cleo's stands, with its own date, and Ben can't tell.
        lifted = app(self.b).post(f"/api/v1/friends/{edge_id}/unblock/")
        self.assertEqual((lifted.status_code, lifted.json()["status"]), (200, "revoked"))
        self.assertEqual(services.blocked_list(self.b), [])
        self.assertEqual(services.blocked_list(self.c), [second])
        self.assertEqual(app(self.b).post(f"/api/v1/friends/{edge_id}/unblock/").status_code, 404)
        self.assertIn("Cleo", self.names(self.b))
        self.assertNotIn("Ben", self.names(self.c))
        services.unblock(self.c, edge_id)
        self.assertEqual(Friendship.objects.get(pk=edge_id).status, "revoked")

    def test_the_second_blocker_can_lift_theirs_first(self):
        edge_id = self.block(self.b, self.c)["friendship_id"]
        self.block(self.c, self.b)
        services.unblock(self.c, edge_id)
        self.assertEqual([len(services.blocked_list(p)) for p in (self.b, self.c)], [1, 0])


class HiddenPersonTests(BlockCase):
    def setUp(self):
        self.build = self.step("Build the frames", self.c)
        self.plant = self.step("Plant the beds", self.b)
        projects.dependency_write(self.a, self.goal.pk, {"blocker_id": self.build.pk, "blocked_id": self.plant.pk})
        self.block(self.b, self.c)

    def test_the_blocker_sees_someone_else_and_every_fact_of_the_work(self):
        plan = self.plan(self.b)
        hidden = next(m for m in plan["members"] if m["id"] == str(self.member(self.c).pk))
        self.assertEqual(
            {key: hidden[key] for key in ("display_name", "handle", "photo_url", "hidden", "status")},
            {"display_name": "Someone else", "handle": None, "photo_url": None, "hidden": True, "status": "active"},
        )
        build = next(s for s in plan["steps"] if s["id"] == str(self.build.pk))
        [owner] = build["owners"]
        self.assertEqual((owner["display_name"], owner["hidden"], owner["handle"]), ("Someone else", True, None))
        self.assertNotIn("cleo", str(plan).lower())
        seen = {s["id"]: (s["title"], s["status"], s["ready"], s["due_date"]) for s in plan["steps"]}
        theirs = {s["id"]: (s["title"], s["status"], s["ready"], s["due_date"]) for s in self.plan(self.a)["steps"]}
        self.assertEqual(seen, theirs)

    def test_nobody_else_sees_a_difference_least_of_all_the_blocked_person(self):
        for person in (self.a, self.c):
            self.assertEqual(self.names(person), ["Aya", "Ben", "Cleo"])
            self.assertFalse(any("hidden" in m for m in self.plan(person)["members"]))

    def test_the_blockers_assistant_never_learns_who(self):
        self.goal.created_by = self.c
        self.goal.save(update_fields=["created_by"])
        project_notes.create(self.c, self.c.user, self.goal.pk, self.build.pk, "Cleo was here", [])
        context = str(project_assistant.runtime_context(self.b))
        self.assertNotIn("cleo", context.lower())
        self.assertIn("Build the frames", context)
        self.assertNotIn("cleo", str(envelope.render_projects(self.b)).lower())
        self.assertIn("@ben", str(project_assistant.runtime_context(self.c)))

    def test_a_request_from_them_still_reaches_me_without_their_name(self):
        SharedGoalMembership.objects.filter(pk=self.member(self.c).pk).update(role="owner")
        step = self.step("Buy the seeds")
        projects.ask(self.c, self.c.user, self.goal.pk, step.pk, [self.member(self.b).pk])
        [moment] = [m for m in services.neighborhood_home(self.b)["moments"] if m["kind"] == "project_ask"]
        self.assertEqual((moment["asked_by_name"], moment["step_title"]), ("Someone", "Buy the seeds"))


class ChoiceTests(BlockCase):
    def test_what_is_offered_follows_what_i_may_do(self):
        self.step("Build", self.c)
        self.step("Plant", self.b)
        [project] = self.options(self.b, self.c)["projects"]
        self.assertEqual(
            project,
            {
                "mission_id": str(self.goal.pk),
                "title": "Garden",
                "only_two": False,
                "invited": False,
                "my_steps_left": 1,
                "their_steps_left": 1,
                "looked_after_by": "Aya",
                "choices": ["keep", "step_back", "leave"],
            },
        )
        answer = self.options(self.a, self.c)
        self.assertEqual((answer["handle"], answer["display_name"]), ("cleo", "Cleo"))
        [project] = answer["projects"]
        # Holding nothing, looking after it alone: Ben joined first, so he'd be next.
        self.assertEqual(project["choices"], ["keep", "leave", "remove"])
        self.assertEqual(project["looked_after_by"], "Ben")

    def test_with_only_two_people_carrying_on_together_is_not_offered(self):
        pair = self.project("Fence", self.c)
        rows = {p["title"]: p for p in self.options(self.a, self.c)["projects"]}
        self.assertEqual(sorted(rows), ["Fence", "Garden"])
        self.assertEqual((rows["Fence"]["only_two"], rows["Fence"]["looked_after_by"]), (True, "Cleo"))
        self.assertEqual(rows["Fence"]["choices"], ["leave", "remove", "finish"])
        rows = {p["title"]: p for p in self.options(self.c, self.a, pair)["projects"]}
        self.assertEqual(rows["Fence"]["choices"], ["leave"])

    def test_an_invitation_is_taken_back_first(self):
        shed = services.create_mission(self.a, self.a.user, member_friendship_ids=[self.edges[1].pk], title="Shed")
        rows = {p["title"]: p for p in self.options(self.a, self.c)["projects"]}
        self.assertEqual((rows["Shed"]["invited"], rows["Shed"]["choices"]), (True, ["remove", "keep"]))
        self.block(self.a, self.c, [(shed, "remove")])
        self.assertEqual(self.member(self.c, shed).status, "declined")

    def test_someone_i_already_blocked_is_not_named_as_the_keeper(self):
        self.block(self.b, self.a)
        [project] = self.options(self.b, self.c)["projects"]
        self.assertEqual(project["looked_after_by"], "Someone else")

    def test_each_choice_does_what_it_says(self):
        mine, theirs = self.step("Plant", self.b), self.step("Build", self.c)

        def open_again(step):
            return access.project_assignments(self.goal).filter(step=step, status="released").exists()

        self.block(self.b, self.c, [(self.goal, "step_back")])
        self.assertEqual((open_again(mine), open_again(theirs)), (True, False))
        self.assertEqual(self.member(self.b).status, "active")
        self.block(self.a, self.c, [(self.goal, "remove")])
        self.assertEqual((self.member(self.c).status, open_again(theirs)), ("removed", True))
        self.block(self.b, self.a, [(self.goal, "leave")])
        self.assertEqual(self.member(self.b).status, "left")

    def test_finish_and_leave_in_one_go(self):
        fence = self.project("Fence", self.c)
        self.block(self.a, self.c, [(fence, "finish"), (self.goal, "leave")])
        fence.refresh_from_db()
        self.assertEqual((fence.status, self.member(self.a).status), ("achieved", "left"))
        self.assertEqual(self.member(self.b).role, "owner")
        # The same request again finds nothing left to do.
        self.block(self.a, self.c, [(fence, "finish"), (self.goal, "leave")])
        # Having left without blocking gives no way back in.
        services.leave_mission(self.b, self.goal.pk)
        self.block(self.b, self.c, code=404)

    def test_a_choice_i_may_not_make_changes_nothing(self):
        self.block(self.b, self.c, [(self.goal, "remove")], code=403)
        self.block(self.b, self.c, [(self.goal, "vanish")], code=400)
        self.assertFalse(Friendship.objects.filter(status="blocked").exists())
        self.assertEqual(self.member(self.c).status, "active")


@override_settings(PROJECT_QUIET_PUSH_TENANT_IDS="")
class NamelessAlertTests(BlockCase):
    def setUp(self):
        self.enterContext(patch("apps.common.apns.apns_configured", return_value=True))
        self.push = self.enterContext(patch("apps.router.push_views._push_to_user_devices", return_value={}))
        SharedGoalMembership.objects.filter(shared_goal=self.goal, tenant=self.c).update(role="owner")
        self.build = self.step("Cleo's private words", self.c, by=self.c)
        self.plant = self.step("Plant the beds", self.b)
        projects.dependency_write(self.a, self.goal.pk, {"blocker_id": self.build.pk, "blocked_id": self.plant.pk})

    def heard(self, person, act):
        self.push.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            act()
        return [c.kwargs["body"] for c in self.push.call_args_list if c.args[0].pk == person.user_id]

    def by_cleo(self):
        """Everything Cleo does that is news about the work, in an order that works."""
        c, goal, build = self.c, self.goal.pk, self.build
        spare = self.step("Spare", self.c, by=c)
        asked = self.step("Asked", by=c)
        me = self.member(self.b).pk
        done = self.step("Ben's", self.b)
        yield "ready", lambda: projects.complete(c, c.user, goal, build.pk)
        yield "asked", lambda: projects.ask(c, c.user, goal, asked.pk, [me])
        yield (
            "changed",
            lambda: projects.patch_step(c, goal, asked.pk, {"version": asked.version, "due_date": "2031-01-02"}),
        )
        projects.set_second_look(self.a, goal, done.pk, True)
        projects.complete(self.b, self.b.user, goal, done.pk)
        yield "confirmed", lambda: projects.confirm(c, c.user, goal, done.pk)
        yield "released", lambda: projects.step_back(c, c.user, goal, {"steps": [{"step_id": str(spare.pk)}]})
        yield "owner", lambda: projects.set_owner_role(c, c.user, goal, {"membership_id": str(me), "role": "owner"})
        yield "left", lambda: services.leave_mission(c, goal)

    EXPECTED = {
        "ready": "You can start your next step. Everything before it is done.",
        "asked": "Someone asked you to take a step in a shared project.",
        "changed": "A project step changed.",
        "confirmed": "A step you finished got its second look. It’s done.",
        "released": "A step in a shared project is open again.",
        "owner": "You’re helping look after a shared project now.",
        "left": "Someone left a shared project.",
    }

    def check_work_gets_through(self, blocker, other):
        self.block(blocker, other)
        heard = {name: self.heard(self.b, act) for name, act in self.by_cleo()}
        self.assertEqual(heard, {name: [text] for name, text in self.EXPECTED.items()})

    def test_the_work_gets_through_to_whoever_blocked(self):
        self.check_work_gets_through(self.b, self.c)

    def test_the_work_gets_through_to_whoever_was_blocked(self):
        self.check_work_gets_through(self.c, self.b)

    def test_personal_things_stay_silent(self):
        self.block(self.b, self.c)
        self.assertEqual(
            self.heard(
                self.b, lambda: project_notes.create(self.c, self.c.user, self.goal.pk, self.plant.pk, "Hello", [])
            ),
            [],
        )

    def test_an_answer_reaches_the_person_who_asked(self):
        step = self.step("Buy the seeds")
        projects.ask(self.c, self.c.user, self.goal.pk, step.pk, [self.member(self.b).pk])
        self.block(self.b, self.c)
        with patch("apps.friends.services._prepare_member_task", return_value={"title": "Seeds"}):
            heard = self.heard(
                self.c, lambda: projects.respond(self.b, self.b.user, self.goal.pk, step.pk, {"answer": "no"})
            )
        self.assertEqual(heard, ["A step you asked about still needs someone."])

    def test_mute_still_wins_and_others_hear_names_as_before(self):
        self.block(self.b, self.c)
        SharedGoalMembership.objects.filter(pk=self.member(self.b).pk).update(muted=True)
        step = self.step("Spare", self.c)
        act = lambda: projects.step_back(self.c, self.c.user, self.goal.pk, {"steps": [{"step_id": str(step.pk)}]})  # noqa: E731
        self.assertEqual(self.heard(self.b, act), [])
        self.assertIn("Cleo", self.push.call_args_list[0].kwargs["body"])
