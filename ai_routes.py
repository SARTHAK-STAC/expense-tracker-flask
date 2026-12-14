from datetime import date

from flask import (
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from services.ai_provider import get_ai_provider_diagnostics
from services.ai_service import (
    AIQuotaExceededError,
    answer_financial_question,
    generate_monthly_ai_report,
    get_ai_usage_summary,
)
from services.analytics import parse_date_safe
from services.financial_context import build_financial_context
from services.financial_insights import (
    compute_financial_forecasts,
    generate_deterministic_insights,
)
from services.subscriptions import get_user_entitlements


def register_ai_routes(app, login_required, require_entitlement):
    """Register Phase 4 AI-Powered Financial Intelligence Engine routes."""

    def _wants_json() -> bool:
        return (
            request.is_json
            or request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json"
        )

    @app.route("/intelligence")
    @login_required
    def intelligence_overview_page():
        user = g.current_user
        user_id = user.id
        cur_code = user.currency or "INR"
        entitlements = get_user_entitlements(user_id)

        month_str = (request.args.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        context, txns = build_financial_context(
            user_id=user_id, currency_code=cur_code, target_month=month_str
        )
        insights = generate_deterministic_insights(context, transactions=txns)
        spending_insights = [
            i
            for i in insights
            if i["insight_type"]
            not in ("portfolio_concentration", "stale_market_data", "net_worth_change")
        ]
        wealth_insights = [
            i
            for i in insights
            if i["insight_type"]
            in ("portfolio_concentration", "stale_market_data", "net_worth_change")
        ]
        forecasts = compute_financial_forecasts(context, transactions=txns)
        usage = get_ai_usage_summary(
            user_id, entitlements=entitlements, config=current_app.config
        )
        provider_diag = get_ai_provider_diagnostics()
        last_qa = session.pop("ai_last_qa", None)

        return render_template(
            "intelligence.html",
            active_page="intelligence",
            context=context,
            insights=insights,
            spending_insights=spending_insights,
            wealth_insights=wealth_insights,
            forecasts=forecasts,
            usage=usage,
            provider_diag=provider_diag,
            last_qa=last_qa,
            selected_month=month_str,
        )

    @app.route("/intelligence/ask", methods=["POST"])
    @login_required
    @require_entitlement("ai_assistant_limited")
    def intelligence_ask():
        user = g.current_user
        entitlements = get_user_entitlements(user.id)
        if request.is_json:
            payload = request.get_json(silent=True) or {}
            question = payload.get("question") or ""
        else:
            question = request.form.get("question") or ""

        try:
            res = answer_financial_question(
                user_id=user.id,
                question=str(question),
                currency_code=user.currency or "INR",
                entitlements=entitlements,
                config=current_app.config,
            )
        except AIQuotaExceededError as exc:
            if _wants_json():
                return jsonify({"error": str(exc), "quota_exceeded": True}), 429
            flash(str(exc), "error")
            return redirect(url_for("intelligence_overview_page")), 429

        if _wants_json():
            return jsonify(res)

        session["ai_last_qa"] = res
        return redirect(url_for("intelligence_overview_page"))

    @app.route("/intelligence/forecasts")
    @login_required
    @require_entitlement("pro_forecasts")
    def intelligence_forecasts_page():
        user = g.current_user
        context, txns = build_financial_context(
            user_id=user.id, currency_code=user.currency or "INR"
        )
        forecasts = compute_financial_forecasts(context, transactions=txns)
        return render_template(
            "intelligence_forecasts.html",
            active_page="forecasts",
            context=context,
            forecasts=forecasts,
        )

    @app.route("/api/intelligence/forecasts")
    @login_required
    @require_entitlement("pro_forecasts")
    def api_intelligence_forecasts():
        user = g.current_user
        context, txns = build_financial_context(
            user_id=user.id, currency_code=user.currency or "INR"
        )
        forecasts = compute_financial_forecasts(context, transactions=txns)
        return jsonify(
            {
                "currency": context["currency"],
                "reporting_month": context["reporting_month"],
                "forecasts": forecasts,
            }
        )

    @app.route("/intelligence/monthly-report")
    @login_required
    def intelligence_monthly_report_page():
        user = g.current_user
        entitlements = get_user_entitlements(user.id)
        month_str = (request.args.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        report = generate_monthly_ai_report(
            user_id=user.id,
            month_str=month_str,
            currency_code=user.currency or "INR",
            entitlements=entitlements,
            include_narrative=False,
        )
        custom_narrative = session.pop("ai_report_narrative", None)
        if custom_narrative and custom_narrative.get("month") == month_str:
            report["narrative"] = custom_narrative["narrative"]
            report["narrative_provider"] = custom_narrative["provider"]

        return render_template(
            "intelligence_report.html",
            active_page="ai_report",
            report=report,
            selected_month=month_str,
        )

    @app.route("/intelligence/monthly-report/detailed", methods=["POST"])
    @login_required
    @require_entitlement("pro_detailed_reports")
    def intelligence_monthly_report_detailed():
        user = g.current_user
        entitlements = get_user_entitlements(user.id)
        month_str = (request.form.get("month") or date.today().strftime("%Y-%m")).strip()
        if len(month_str) != 7 or not parse_date_safe(f"{month_str}-01"):
            month_str = date.today().strftime("%Y-%m")

        report = generate_monthly_ai_report(
            user_id=user.id,
            month_str=month_str,
            currency_code=user.currency or "INR",
            entitlements=entitlements,
            include_narrative=True,
        )
        session["ai_report_narrative"] = {
            "month": month_str,
            "narrative": report["narrative"],
            "provider": report["narrative_provider"],
        }
        flash(f"Generated monthly executive brief ({report['narrative_provider']}).", "success")
        return redirect(url_for("intelligence_monthly_report_page", month=month_str))
