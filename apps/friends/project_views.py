"""App-JWT-only project API; runtime credentials never authorize a mutation."""

from django.db import transaction
from django.http import HttpResponse
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.router.chat_gates import _tenant_allowed
from apps.tenants.authentication import JWTAuthenticationWithRLS

from . import access, project_blocks, project_notes, project_prep
from . import project_services as projects
from .mission_actions import MissionAction as A
from .project_flags import projects_v2_enabled
from .throttling import StepNoteDayThrottle
from .views import FriendsView


class ProjectView(FriendsView):
    authentication_classes = [JWTAuthenticationWithRLS]

    def get_tenant(self, request):
        tenant = getattr(request.user, "tenant", None)
        if not projects_v2_enabled(tenant):
            raise NotFound("No such endpoint.")
        return super().get_tenant(request)

    def data(self, request):
        if not isinstance(request.data, dict):
            raise ValidationError("An object is required.")
        return request.data

    def handle_exception(self, exc):
        """Project refusals are sentences written for the person ("You already asked
        about this step today."). DRF renders a bare-string ValidationError as a JSON
        list, which the apps don't show; send it as ``non_field_errors`` so they do."""
        if isinstance(exc, ValidationError) and isinstance(exc.detail, list):
            exc = ValidationError({"non_field_errors": exc.detail})
        return super().handle_exception(exc)


class PlanView(ProjectView):
    def get(self, request, mission_id):
        return Response(projects.get_plan(self.get_tenant(request), mission_id))


class StepsView(ProjectView):
    def post(self, request, mission_id):
        step = projects.create_step(self.get_tenant(request), request.user, mission_id, self.data(request))
        return Response({"step_id": str(step.id), "version": step.version}, status=201)


class StepView(ProjectView):
    def patch(self, request, mission_id, step_id):
        step = projects.patch_step(self.get_tenant(request), mission_id, step_id, self.data(request))
        return Response({"step_id": str(step.id), "version": step.version})

    def delete(self, request, mission_id, step_id):
        projects.delete_step(self.get_tenant(request), mission_id, step_id)
        return Response(status=204)


class MembersView(ProjectView):
    """POST more of my neighbors into a project I own (they get an invitation)."""

    def post(self, request, mission_id):
        invited = projects.add_members(
            self.get_tenant(request), mission_id, self.data(request).get("member_friendship_ids")
        )
        return Response({"invited": len(invited)}, status=201)


class MemberActionView(ProjectView):
    def post(self, request, mission_id, membership_id, action):
        return Response(
            projects.change_member(
                self.get_tenant(request),
                request.user,
                mission_id,
                membership_id,
                self.data(request),
                cancel=action == "cancel-invite",
            )
        )


class MemberBlockView(ProjectView):
    """GET what blocking this person would mean for the projects we share; POST to block
    them with a choice for each. Works for anyone in the project, neighbor or not."""

    def get(self, request, mission_id, membership_id):
        return Response(project_blocks.options(self.get_tenant(request), mission_id, membership_id))

    def post(self, request, mission_id, membership_id):
        edge = project_blocks.block(
            self.get_tenant(request), request.user, mission_id, membership_id, self.data(request)
        )
        return Response({"friendship_id": str(edge.id), "status": "blocked"})


class ProjectLifecycleView(ProjectView):
    def post(self, request, mission_id, action):
        return Response(
            projects.finish_project(
                self.get_tenant(request), request.user, mission_id, self.data(request), reopen=action == "reopen"
            )
        )


class AskFinishView(ProjectView):
    """POST: an active member asks the owners to mark an all-done project finished."""

    def post(self, request, mission_id):
        self.data(request)
        projects.ask_to_finish(self.get_tenant(request), request.user, mission_id)
        return Response({"mission_id": str(mission_id), "finish_asked": True})


class ProjectDeleteView(ProjectView):
    """POST: an owner deletes the project for everyone."""

    def post(self, request, mission_id):
        projects.delete_project(self.get_tenant(request), mission_id)
        return Response({"mission_id": str(mission_id), "status": "abandoned"})


class StepBackView(ProjectView):
    """POST: let go of some or all of my open steps, staying in the project."""

    def post(self, request, mission_id):
        released = projects.step_back(self.get_tenant(request), request.user, mission_id, self.data(request))
        return Response({"released": len(released)})


class OwnersView(ProjectView):
    """POST: an owner makes another member an owner too, or steps down."""

    def post(self, request, mission_id):
        target = projects.set_owner_role(self.get_tenant(request), request.user, mission_id, self.data(request))
        return Response({"membership_id": str(target.id), "role": target.role})


class LinkedProjectsView(ProjectView):
    """GET my projects linked to my own Horizons goals."""

    def get(self, request):
        return Response(projects.linked_projects(self.get_tenant(request)))


class StepActionView(ProjectView):
    def post(self, request, mission_id, step_id, action):
        tenant = self.get_tenant(request)
        data = self.data(request)
        if action == "ask":
            projects.ask(tenant, request.user, mission_id, step_id, data.get("membership_ids"))
            return Response({"step_id": str(step_id), "status": "asked"})
        if action == "respond":
            assignment = projects.respond(tenant, request.user, mission_id, step_id, data)
            return Response({"assignment_id": str(assignment.id), "status": assignment.status})
        if action == "second-look":
            step = projects.set_second_look(tenant, mission_id, step_id, data.get("on"))
        elif action == "confirm":
            step = projects.confirm(tenant, request.user, mission_id, step_id)
        elif action == "question":
            step = projects.question(tenant, request.user, mission_id, step_id, data)
        elif action == "keep":
            step = projects.keep_step(tenant, mission_id, step_id)
        else:
            step = projects.complete(tenant, request.user, mission_id, step_id, reopen=action == "reopen", data=data)
        return Response({"step_id": str(step.id), "status": step.status, "version": step.version})


class MilestonesView(ProjectView):
    def post(self, request, mission_id):
        item = projects.milestone_write(self.get_tenant(request), mission_id, self.data(request))
        return Response({"milestone_id": str(item.id)}, status=201)


class MilestoneView(ProjectView):
    def patch(self, request, mission_id, milestone_id):
        item = projects.milestone_write(
            self.get_tenant(request), mission_id, self.data(request), milestone_id=milestone_id
        )
        return Response({"milestone_id": str(item.id)})

    def delete(self, request, mission_id, milestone_id):
        projects.milestone_write(self.get_tenant(request), mission_id, milestone_id=milestone_id, delete=True)
        return Response(status=204)


class DependenciesView(ProjectView):
    def post(self, request, mission_id):
        item = projects.dependency_write(self.get_tenant(request), mission_id, self.data(request))
        return Response({"dependency_id": str(item.id)}, status=201)


class DependencyView(ProjectView):
    def delete(self, request, mission_id, dependency_id):
        projects.dependency_write(self.get_tenant(request), mission_id, dependency_id=dependency_id)
        return Response(status=204)


class MembershipView(ProjectView):
    """PATCH my own membership: ``linked_goal_id`` (my Horizons goal, or null),
    ``muted`` (no pushes from this project for me), and/or ``archived`` (put the
    project away for me). Nobody else sees these."""

    def patch(self, request, mission_id):
        data = self.data(request)
        if set(data) - {"linked_goal_id", "muted", "archived"} or not data:
            raise ValidationError("Only linked_goal_id, muted and archived can be changed here.")
        tenant = self.get_tenant(request)
        if "muted" in data and type(data["muted"]) is not bool:
            raise ValidationError("muted must be true or false.")
        if "archived" in data and type(data["archived"]) is not bool:
            raise ValidationError("archived must be true or false.")
        member = None
        if "linked_goal_id" in data:
            member = projects.set_linked_goal(tenant, mission_id, data.get("linked_goal_id"))
        if "muted" in data:
            member = projects.set_muted(tenant, mission_id, data["muted"])
        if "archived" in data:
            member = projects.set_archived(tenant, mission_id, data["archived"])
        response = {
            "linked_goal_id": str(member.linked_goal_id) if member.linked_goal_id else None,
            "muted": member.muted,
        }
        if "archived" in data:
            response["archived"] = member.archived_at is not None
        return Response(response)


# ── Assistant drafts + proposals: the HUMAN side (app JWT only) ────────────────


class DraftsView(ProjectView):
    def get(self, request):
        from . import project_assistant as assistant

        return Response(assistant.list_drafts(self.get_tenant(request)))


class DraftView(ProjectView):
    def get(self, request, draft_id):
        from . import project_assistant as assistant

        return Response(assistant.get_draft(self.get_tenant(request), draft_id))

    def patch(self, request, draft_id):
        from . import project_assistant as assistant

        return Response(assistant.update_draft(self.get_tenant(request), draft_id, self.data(request).get("payload")))

    def delete(self, request, draft_id):
        from . import project_assistant as assistant

        assistant.delete_draft(self.get_tenant(request), draft_id)
        return Response(status=204)


class DraftPublishView(ProjectView):
    def post(self, request, draft_id):
        from . import project_assistant as assistant

        extra = self.data(request).get("member_friendship_ids") or []
        if not isinstance(extra, list):
            raise ValidationError("member_friendship_ids must be a list.")
        result = assistant.publish_draft(self.get_tenant(request), request.user, draft_id, extra)
        return Response(result, status=201)


class ProposalsView(ProjectView):
    """GET my pending suggestions (optionally ``?mission_id=``)."""

    def get(self, request):
        from . import project_assistant as assistant

        return Response(assistant.list_proposals(self.get_tenant(request), request.query_params.get("mission_id")))


class ProposalActionView(ProjectView):
    def post(self, request, proposal_id, action):
        from . import project_assistant as assistant

        tenant = self.get_tenant(request)
        if action == "approve":
            return Response(assistant.approve(tenant, request.user, proposal_id))
        return Response(assistant.reject(tenant, proposal_id))


class StepNotesView(ProjectView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_throttles(self):
        if self.request.method == "POST":
            return [StepNoteDayThrottle()]
        return []

    def dispatch(self, request, *args, **kwargs):
        if request.method == "POST":
            # Moderation is network I/O; pin a backend only for each short DB phase.
            return APIView.dispatch(self, request, *args, **kwargs)
        return super().dispatch(request, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        with transaction.atomic():
            return super().initial(request, *args, **kwargs)

    def get(self, request, mission_id, step_id):
        return Response(project_notes.list_notes(self.get_tenant(request), mission_id, step_id))

    def post(self, request, mission_id, step_id):
        from apps.tenants.middleware import set_rls_context

        data = self.data(request)
        tenant = self.get_tenant(request)
        with transaction.atomic():
            set_rls_context(tenant_id=tenant.id, user_id=request.user.id, as_tenant=True)
            access.authorize_mission(
                tenant, A.ADD_NOTE, {"mission_id": mission_id, "step_id": step_id, "preflight": True}
            )
        if set(data) - {"text", "photos"} or set(request.FILES) - {"photos"}:
            raise ValidationError("Unknown note fields.")
        text, prepared = project_notes.prepare(data.get("text"), request.FILES.getlist("photos"))
        with transaction.atomic():
            set_rls_context(tenant_id=tenant.id, user_id=request.user.id, as_tenant=True)
            result = project_notes.create(tenant, request.user, mission_id, step_id, text, prepared)
        return Response(result, status=201)


class StepNoteView(ProjectView):
    def patch(self, request, mission_id, note_id):
        return Response(project_notes.edit(self.get_tenant(request), mission_id, note_id, self.data(request)))

    def delete(self, request, mission_id, note_id):
        project_notes.delete(self.get_tenant(request), mission_id, note_id)
        return Response(status=204)


class StepNotePhotoView(ProjectView):
    def get(self, request, mission_id, photo_id):
        row = project_notes.photo(self.get_tenant(request), mission_id, photo_id)
        response = HttpResponse(bytes(row.image), content_type="image/jpeg")
        response["Cache-Control"] = "private, max-age=86400"
        return response


class StepPrepView(ProjectView):
    def get_tenant(self, request):
        tenant = getattr(request.user, "tenant", None)
        if not _tenant_allowed(tenant, "STEP_PREP_TENANT_IDS"):
            raise NotFound("No such endpoint.")
        return super().get_tenant(request)

    def post(self, request, mission_id, step_id):
        prep = project_prep.start(self.get_tenant(request), request.user, mission_id, step_id)
        return Response(project_prep.payload(prep))


class StepPrepStopView(StepPrepView):
    def post(self, request, mission_id, step_id):
        prep = project_prep.stop(self.get_tenant(request), mission_id, step_id)
        return Response(project_prep.payload(prep))


class StepPrepChooseView(StepPrepView):
    def post(self, request, mission_id, step_id):
        tenant = self.get_tenant(request)
        prep = project_prep.choose(tenant, mission_id, step_id, self.data(request).get("choice"))
        return Response(project_prep.payload(prep))


class StepPrepsView(StepPrepView):
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        return Response(project_prep.list_mine(self.get_tenant(request)))
