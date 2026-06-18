"""Flask dashboard for the prediction-market arb bot.

Lifted from the sibling bot's Flask pattern, customized for prediction-market
context: detected arbs with tax-bucket + validation status, open positions with
failure-mode/bailout tracking, and the per-year tax summary showing the
1256-vs-gambling bucket split.

    py dashboard.py        # http://127.0.0.1:5001
"""
from __future__ import annotations

from datetime import datetime

from flask import Flask, render_template_string

import config
import database
import event_matcher
import reporting
import tax_ledger

app = Flask(__name__)

PAGE = """
<!doctype html><html><head><title>PredMarket Arb Bot</title>
<style>
 body{font-family:ui-monospace,Menlo,Consolas,monospace;background:#0f1115;color:#e6e6e6;margin:0;padding:24px}
 h1{font-size:20px}h2{font-size:15px;color:#8ab4f8;margin-top:28px}
 .grid{display:flex;gap:16px;flex-wrap:wrap}
 .card{background:#1a1d24;border:1px solid #2a2f3a;border-radius:8px;padding:12px 16px;min-width:160px}
 .k{color:#8a94a6;font-size:11px;text-transform:uppercase}.v{font-size:18px;margin-top:4px}
 table{border-collapse:collapse;width:100%;margin-top:8px;font-size:13px}
 th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #232733}
 th{color:#8a94a6;font-weight:600}
 .tag{padding:1px 7px;border-radius:10px;font-size:11px}
 .validated{background:#1e3a2a;color:#57f287}.unvalidated{background:#3a371e;color:#fee75c}
 .single{background:#1e2a3a;color:#5865f2}.cross{background:#3a1e2a;color:#ed4245}
 .warn{color:#fee75c}
</style></head><body>
<h1>Prediction Market Arb Bot {% if not exec_on %}<span class="tag unvalidated">DETECTION-ONLY</span>{% endif %}</h1>
<div class="grid">
  <div class="card"><div class="k">Strategy</div><div class="v">{{cfg.strategy}}</div></div>
  <div class="card"><div class="k">Tax mode</div><div class="v">{{cfg.tax_mode}}</div></div>
  <div class="card"><div class="k">State</div><div class="v">{{cfg.state}}{% if pa_hostile %} <span class="warn">(no state loss deduction)</span>{% endif %}</div></div>
  <div class="card"><div class="k">Kalshi env</div><div class="v">{{cfg.kalshi_env}}</div></div>
  <div class="card"><div class="k">Max stake</div><div class="v">${{cfg.max_stake_usd}}</div></div>
  <div class="card"><div class="k">Approved pairs</div><div class="v">{{n_approved}}</div></div>
</div>

<h2>Recent detected arbs</h2>
<table><tr><th>When</th><th>Event</th><th>Bucket</th><th>Gross</th><th>Net</th><th>Stake</th><th>Status</th></tr>
{% for a in arbs %}
<tr>
 <td>{{a.detected_at}}</td><td>{{a.canonical_event}}</td>
 <td><span class="tag {{'single' if a.tax_bucket=='single_bucket' else 'cross'}}">{{a.tax_bucket}}</span></td>
 <td>{{'%.2f'|format(a.gross_edge*100)}}%</td>
 <td>{{'%.2f'|format((a.net_edge or 0)*100)}}%</td>
 <td>${{'%.2f'|format(a.total_stake or 0)}}</td>
 <td><span class="tag {{'validated' if a.validated else 'unvalidated'}}">{{'VALIDATED' if a.validated else 'UNVALIDATED'}}</span></td>
</tr>
{% else %}<tr><td colspan="7">No arbs detected yet. Run <code>py seed_sample.py && py live.py --once</code>.</td></tr>{% endfor %}
</table>

<h2>Open positions</h2>
<table><tr><th>Opened</th><th>Event</th><th>Bucket</th><th>Status</th><th>Failure mode</th><th>Bailout</th></tr>
{% for p in positions %}
<tr><td>{{p.opened_at}}</td><td>{{p.canonical_event}}</td><td>{{p.tax_bucket}}</td>
 <td>{{p.status}}</td><td>{{p.failure_mode or '—'}}</td><td>{{'yes' if p.bailout_invoked else 'no'}}</td></tr>
{% else %}<tr><td colspan="6">No positions (detection-only).</td></tr>{% endfor %}
</table>

<h2>Measurement window</h2>
<div class="grid">
  <div class="card"><div class="k">Detected / validated</div><div class="v">{{rep.detection.detected}} / {{rep.detection.validated}}</div></div>
  <div class="card"><div class="k">Mean net edge</div><div class="v">{{'%.2f'|format(rep.detection.avg_net_edge*100)}}%</div></div>
  <div class="card"><div class="k">Realized vs expected</div><div class="v">{{'%.2f'|format(rep.edge.mean_realized*100)}}% / {{'%.2f'|format(rep.edge.mean_expected*100)}}%</div></div>
  <div class="card"><div class="k">Mean slippage</div><div class="v">{{'%.3f'|format(rep.slippage.mean_abs)}}</div></div>
  <div class="card"><div class="k">Bailouts / unhedged</div><div class="v">{{rep.bailouts.bailouts}} / <span class="{{'warn' if rep.bailouts.unhedged else ''}}">{{rep.bailouts.unhedged}}</span></div></div>
  <div class="card"><div class="k">Realized P&amp;L</div><div class="v">${{'%.2f'|format(rep.pnl.total_pnl)}}</div></div>
</div>
<table><tr><th>Failure mode</th><th>Count</th></tr>
{% for m, v in rep.failure_modes.items() %}
<tr><td>{{m}} — {{v.label}}</td><td>{{v.count}}</td></tr>
{% else %}<tr><td colspan="2">No simulated/executed positions yet.</td></tr>{% endfor %}
</table>

<h2>Recent approvals</h2>
<table><tr><th>When</th><th>Event</th><th>Decision</th><th>Mode</th><th>By</th><th>Edge</th><th>Stake</th></tr>
{% for a in approvals %}
<tr><td>{{a.decided_at}}</td><td>{{a.canonical_event}}</td>
 <td>{{a.decision}}</td><td>{{a.mode}}</td><td>{{a.decided_by or '—'}}</td>
 <td>{{'%.2f'|format((a.net_edge or 0)*100)}}%</td><td>${{'%.2f'|format(a.total_stake or 0)}}</td></tr>
{% else %}<tr><td colspan="7">No approval decisions yet.</td></tr>{% endfor %}
</table>

<h2>Tax summary {{tax_year}}</h2>
<table><tr><th>Form</th><th>Legs</th><th>Gain / loss</th></tr>
{% for form, v in tax.by_form.items() %}
<tr><td>{{form}}</td><td>{{v.legs}}</td><td>${{'%.2f'|format(v.gain_loss)}}</td></tr>
{% else %}<tr><td colspan="3">No settled legs yet.</td></tr>{% endfor %}
</table>
<p class="warn">{{tax.note}}</p>
</body></html>
"""


@app.route("/")
def index():
    arbs = database.list_arbs(limit=50)
    positions = database.list_positions(limit=50)
    year = datetime.now().year
    return render_template_string(
        PAGE,
        cfg=config.config_summary(),
        exec_on=config.EXECUTION_ENABLED,
        pa_hostile=config.OPERATOR_STATE == "PA",
        n_approved=len(event_matcher.load_approved_pairs()),
        arbs=arbs,
        positions=positions,
        approvals=database.list_approvals(limit=20),
        rep=reporting.measurement_window_report(year),
        tax=tax_ledger.year_summary(year),
        tax_year=year,
    )


if __name__ == "__main__":
    database.init_db()
    app.run(host="127.0.0.1", port=5001, debug=False)
