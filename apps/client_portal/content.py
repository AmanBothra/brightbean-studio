"""Client-facing channels, post threads, analytics and file submissions."""

from calendar import Calendar
from datetime import date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, When
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from apps.analytics import services as insights
from apps.approvals.comments import create_comment, get_comments_for_post
from apps.approvals.models import PostComment
from apps.composer.models import PlatformPost, Post
from apps.media_library.models import MediaAsset
from apps.media_library.quotas import StorageQuotaExceededError
from apps.media_library.services import create_asset
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount

from .decorators import portal_auth_required

VISIBLE_STATES = ("pending_client", "approved", "on_hold", "scheduled", "published")


def visible_channels(workspace):
    return PlatformPost.objects.filter(
        post__workspace=workspace,
        social_account__workspace=workspace,
        status__in=VISIBLE_STATES,
    ).select_related("post", "social_account")


@portal_auth_required
@require_GET
def calendar(request):
    workspace = request.portal_workspace
    zone = ZoneInfo(workspace.effective_timezone or "UTC")
    today = timezone.localdate(timezone=zone)
    try:
        first = date.fromisoformat(request.GET.get("month", today.strftime("%Y-%m")) + "-01")
        if not 2 <= first.year <= 9998:
            raise ValueError
        previous = first - timedelta(days=1)
        end = (first + timedelta(days=32)).replace(day=1)
    except ValueError, OverflowError:
        return HttpResponseBadRequest("Choose a valid month.")
    rows = (
        visible_channels(workspace)
        .annotate(
            slot=Case(
                When(
                    status="published",
                    then=Coalesce("published_at", "post__published_at", "scheduled_at", "post__scheduled_at"),
                ),
                default=Coalesce("scheduled_at", "post__scheduled_at", "post__proposed_publish_at"),
            )
        )
        .filter(
            slot__gte=datetime.combine(first, datetime.min.time(), zone),
            slot__lt=datetime.combine(end, datetime.min.time(), zone),
        )
        .order_by("slot", "pk")
    )
    by_date = {}
    for row in rows:
        by_date.setdefault(timezone.localdate(row.slot, zone), []).append(row)
    weeks = [
        [(day, by_date.get(day, [])) for day in week] for week in Calendar().monthdatescalendar(first.year, first.month)
    ]
    return render(
        request,
        "client_portal/calendar.html",
        dict(
            workspace=workspace,
            month=first,
            previous=previous,
            following=end,
            today=today,
            weeks=weeks,
            zone=zone,
            entries=by_date,
        ),
    )


@portal_auth_required
@require_http_methods(["GET", "POST"])
def discussion(request, post_id):
    workspace = request.portal_workspace
    channels = visible_channels(workspace).filter(post_id=post_id)
    post = get_object_or_404(Post, pk=post_id, workspace=workspace)
    if request.method == "POST":
        text = request.POST.get("body", "").strip()
        if not 1 <= len(text) <= 5000:
            return HttpResponseBadRequest("Use 1 to 5,000 characters.")
        with transaction.atomic():
            if not channels.select_for_update(of=("self",)).order_by("pk").exists():
                raise Http404
            parent_id = request.POST.get("parent_id")
            if parent_id:
                try:
                    parent_id = UUID(parent_id)
                except ValueError:
                    raise Http404 from None
                get_object_or_404(
                    PostComment.objects.select_for_update(),
                    pk=parent_id,
                    post=post,
                    parent_comment=None,
                    deleted_at=None,
                    visibility=PostComment.Visibility.EXTERNAL,
                )
            create_comment(post, request.user, text, PostComment.Visibility.EXTERNAL, parent_id=parent_id)
        return redirect("client_portal:discussion", post_id=post.id)
    rows = list(channels)
    if not rows:
        raise Http404
    return render(
        request,
        "client_portal/discussion.html",
        dict(
            workspace=workspace, channels=rows, comments=get_comments_for_post(post, request.user, external_only=True)
        ),
    )


@portal_auth_required
@require_GET
def analytics(request):
    workspace = request.portal_workspace
    if not request.portal_can_analyze:
        raise PermissionDenied
    enabled = AnalyticsPlatformConfig.enabled_platforms()
    accounts = [
        a
        for a in SocialAccount.objects.filter(workspace=workspace, connection_status="connected").order_by(
            "platform", "account_name"
        )
        if insights.analytics_availability(a.platform, enabled) is None
    ]
    selected = request.GET.get("account")
    account = next((a for a in accounts if not selected or str(a.pk) == selected), None)
    if selected and not account:
        raise Http404
    ranges = (7, 30, 90)
    days = int(request.GET["range"]) if request.GET.get("range") in ("7", "30", "90") else 30
    context = dict(workspace=workspace, accounts=accounts, active=account, ranges=ranges, days=days)
    if account:
        bundle = insights.account_analytics_bundle(account, days)
        cards = insights.hero_cards(account, days, bundle=bundle)
        engagement = insights.engagement_card(account, days, bundle=bundle)
        # Missing snapshots must not be presented as measured zeroes.
        # YouTube uses its own period reports and availability rules.
        if "native_current" not in bundle:
            for card in cards + (engagement["parts"] if engagement else []):
                present = bundle["present_map"].get(card["metric"], [])
                card["derived"].available = any(present[-days:])
                card["derived"].comparison_available = card["derived"].available and any(present[:-days])
            if engagement:
                rate = engagement["rate"]
                rate.available = bool(engagement["formula"]) and any(
                    c["derived"].available for c in engagement["parts"]
                )
                rate.comparison_available = rate.available and any(
                    c["derived"].comparison_available for c in engagement["parts"]
                )
        context.update(
            cards=cards,
            engagement=engagement,
            attribution=insights.calculated_metrics_note(account, cards=cards, engagement=engagement),
            captured=bundle.get("max_captured_at"),
            period=bundle.get("reporting_period"),
            content_noun=insights.content_noun(account),
        )
    return render(request, "client_portal/analytics.html", context)


@portal_auth_required
@require_http_methods(["GET", "POST"])
def assets(request):
    workspace = request.portal_workspace
    if not request.portal_can_upload:
        raise PermissionDenied
    categories = {"portal_media": "Media", "portal_brand": "Brand asset"}
    if request.method == "POST":
        category = request.POST.get("category", "portal_media")
        uploads = request.FILES.getlist("files")
        if category not in categories or not 1 <= len(uploads) <= 10:
            return HttpResponseBadRequest("Choose a category and 1 to 10 files.")
        for upload in uploads:
            try:
                create_asset(
                    workspace.organization,
                    workspace,
                    upload,
                    request.user,
                    source=category,
                    tags=[categories[category]],
                )
            except ValidationError as exc:
                messages.error(request, f"{upload.name} — {' '.join(exc.messages)}")
            except StorageQuotaExceededError:
                messages.error(request, "Workspace storage is full. Please contact the team.")
                break
            else:
                messages.success(request, f"Uploaded {upload.name}")
        return redirect("client_portal:assets")
    files = MediaAsset.objects.filter(workspace=workspace, uploaded_by=request.user, source__in=categories).order_by(
        "-created_at"
    )
    return render(
        request,
        "client_portal/assets.html",
        dict(workspace=workspace, categories=categories, files=Paginator(files, 24).get_page(request.GET.get("page"))),
    )
