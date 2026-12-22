"""
PUROCLEAN | PROJECT HEALTH
Live Albiware dashboard based on Alejandro's workbook.
Read-only: projects, project assignments, invoices, payments.

Install:
    python -m pip install -U streamlit pandas plotly requests tzdata

Run:
    python -m streamlit run puroclean_ceo_dashboard.py --server.address 127.0.0.1

Streamlit Secrets:
    ALBI_API_KEY_WR = "your WR key"
    ALBI_API_KEY_GS = "your GS key"

ALBI_API_KEY is an optional common fallback. No OpenAI key required.
The operational scoring uses the workbook's original rules.
All financial values come from live Albi records; outstanding receivables
are positive invoice remaining balances, not liabilities owed to shareholders.
Unknown data is shown as unavailable rather than filled with invented values.
"""
from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import requests
import streamlit as st

BASE = "https://publicapi.albiware.com/api/v1"
OFFICES = {"WR": "1685", "GS": "1684"}
OFFICE_NAME = {"WR": "Wilton | Ridgefield", "GS": "Greenwich | Stamford"}
FEEDS = {"projects": "projects", "invoices": "project-invoices",
         "payments": "project-payments"}
PM_ROLE, PC_ROLE = "12479", "12482"
HEALTH_COLORS = {"Critical": "#C23A42", "At Risk": "#E4A23E",
                 "Healthy": "#288D79", "Needs data": "#8995A3"}
STAGES = {"new": "Intake", "estimating": "Pre-Work", "pending approval": "Pre-Work",
          "scheduled": "Active", "in production": "Active",
          "final file review": "Closeout", "receivables": "Closeout",
          "completed ready to invoice": "Closeout"}
STAGE_ORDER = ["Intake", "Pre-Work", "Active", "Closeout", "Other"]
URGENT = {"water mitigation", "emergency services", "biohazard"}
FIN_COLS = ["Invoiced", "Outstanding", "Overdue", "Unknown due", "Recorded payments"]
FIN_KIND = dict.fromkeys(FIN_COLS[:4], "invoices") | {"Recorded payments": "payments"}
PROJECT_COLS = ["Office", "Project ID", "Project", "Job number", "Customer", "Service",
                "Status", "PM", "Coordinator", "Payer", "Property", "City",
                "Created", "Updated", "Closed", "Metadata"]
ET = ZoneInfo("America/New_York")

def now():
    return datetime.now(ET)

def setting(key):
    try:
        return str(st.secrets.get(key) or os.getenv(key) or "").strip()
    except Exception:
        return str(os.getenv(key) or "").strip()

def sid(v):
    if isinstance(v, dict):
        return sid(v.get("id"))
    return "" if v is None else str(v).strip()

def name(v):
    if isinstance(v, dict):
        return str(v.get("name") or v.get("fullName") or v.get("displayName") or "").strip()
    if isinstance(v, list):
        return ", ".join(filter(None, (name(x) for x in v)))
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()

def choose(*values):
    return next((name(v) for v in values if name(v)), "")

def truth(v):
    return v is True or str(v).strip().lower() in {"true", "1", "yes"}

def closed(v):
    if v is None or pd.isna(v):
        return None
    t = str(v).strip().lower()
    if t in {"true","yes","1"}: return True
    if t in {"false","no","0"}: return False
    return None

def active(r):
    return not truth(r.get("isDeleted")) and not truth(r.get("isVoided")) and name(r.get("status")).lower() not in {"voided","deleted","cancelled","canceled"}

def cents(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if d.is_finite() else None
    except (ValueError, TypeError, InvalidOperation):
        return None

def dollars(c):
    return None if c is None else c / 100

def money(v):
    return "N/A" if v is None or pd.isna(v) else f"${v:,.0f}"

def d_date(v):
    # Albi business dates are calendar dates; preserve the date component.
    try:
        return date.fromisoformat(str(v)[:10])
    except (ValueError, TypeError):
        return None

def days_since(v, asof):
    d = d_date(v)
    return max(0, (asof-d).days) if d else None

def normalize(v):
    return " ".join(name(v).casefold().split())

class APIError(RuntimeError):
    pass

def get(s, k, path, params=None, bearer=False):
    url = BASE + "/" + path.lstrip("/")
    # Existing notes integration used Bearer; finance and staff used X-API-KEY.
    # Try the alternate header once on an authentication/permission response.
    styles = [bearer, not bearer]
    for mode in styles:
        headers = {"Accept":"application/json"}
        headers.update({"Authorization": f"Bearer {k}"} if mode else {"X-API-KEY": k})
        for attempt in range(3):
            try:
                r = s.get(url, headers=headers, params=params, timeout=(7,30), allow_redirects=False)
            except requests.RequestException:
                if attempt < 2:
                    time.sleep(attempt + 1); continue
                raise APIError("Connection failed or timed out.") from None
            if r.status_code in (429,500,502,503,504) and attempt < 2:
                try: delay = min(15, max(1,float(r.headers.get("Retry-After",attempt+1))))
                except ValueError: delay = attempt+1
                time.sleep(delay); continue
            if r.status_code in (401,403) and mode == styles[0]:
                break
            if r.status_code != 200:
                raise APIError(f"HTTP {r.status_code}; verify key permissions or try later.")
            try:
                body = r.json()
            except ValueError:
                raise APIError("Invalid JSON response.") from None
            if isinstance(body, dict) and body.get("status") not in (None,1,"1","Success","success"):
                raise APIError("Albi returned a non-success status.")
            return body
    raise APIError("Authentication failed.")

def paginate(s,k,path,params=None,bearer=False,limit=100,max_pages=500):
    p = {"limit":limit, **(params or {})}
    rows, seen = [], set()
    for page in range(1,max_pages+1):
        body = get(s,k,path,p,bearer=bearer)
        records = body if isinstance(body,list) else body.get("data") if isinstance(body,dict) else None
        if not isinstance(records,list) or any(not isinstance(x,dict) for x in records):
            raise APIError("Unexpected paginated response.")
        rows.extend(records)
        token = body.get("continuationToken") if isinstance(body,dict) else None
        if not token:
            if isinstance(body,dict) and truth(body.get("hasMore")):
                raise APIError("Incomplete feed (missing continuation token).")
            return rows,page
        if str(token) in seen:
            raise APIError("Repeated continuation token; feed incomplete.")
        seen.add(str(token)); p["continuationToken"] = token
    raise APIError("Pagination safety limit reached.")

def company_ok(r,o):
    return not sid(r.get("companyId")) or sid(r.get("companyId")) == OFFICES[o]

def pull_feed(o,k,kind):
    try:
        with requests.Session() as s:
            rows,pages = paginate(s,k,FEEDS[kind],{"companyId":OFFICES[o],"includeDeleted":"false"},
                                  bearer=kind=="projects",limit=50 if kind=="projects" else 100)
        dedup = {}
        for r in rows:
            if not company_ok(r,o):
                raise APIError("Cross-company records received; feed rejected.")
            rid = sid(r.get("id"))
            if not rid:
                raise APIError("Missing record ID.")
            if rid not in dedup or str(r.get("updatedAt") or r.get("createdAt") or "") >= str(dedup[rid].get("updatedAt") or dedup[rid].get("createdAt") or ""):
                dedup[rid] = r
        data = [dict(r,_office=o) for r in dedup.values() if active(r)]
        return data, {"Office":o,"Feed":kind,"Result":"Complete","Records":len(data),"Pages":pages,"Detail":""}
    except Exception as e:
        return [], {"Office":o,"Feed":kind,"Result":"Failed","Records":None,"Pages":None,
                    "Detail":str(e) if isinstance(e,APIError) else "Unexpected extraction error."}

@st.cache_data(ttl=600, max_entries=12, show_spinner=False)
def load_feeds(credentials):
    feeds={k:[] for k in FEEDS}; audit=[]
    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks=[pool.submit(pull_feed,o,k,kind) for o,k in credentials for kind in FEEDS]
        for t in as_completed(tasks):
            rows,log=t.result(); feeds[log["Feed"]].extend(rows); audit.append(log)
    return feeds,audit,now()

def project_row(r):
    o=r["_office"]; pid=sid(r.get("id"))
    address=r.get("address") if isinstance(r.get("address"),dict) else {}
    return {"Office":o,"Project ID":pid,"Project":choose(r.get("name"),r.get("uniqueNumber"),f"Project {pid}"),
            "Job number":name(r.get("uniqueNumber")),"Customer":choose(r.get("customer"),r.get("insured"),r.get("contact")),
            "Service":choose(r.get("projectType"),r.get("type")) or "Unknown",
            "Status":name(r.get("status")) or "Unknown",
            "PM":choose(r.get("projectManager"),r.get("manager")) or "Unknown",
            "Coordinator":name(r.get("projectCoordinator")) or "Unknown",
            "Payer":choose(r.get("labels"),r.get("label"),r.get("payer")),
            "Property":name(r.get("propertyType")),"City":choose(address.get("city"),r.get("city")),
            "Created":r.get("createdAt"),"Updated":r.get("updatedAt"),"Closed":closed(r.get("closed")),
            "Metadata":"Project list"}

def enrich_one(o,k,pid,source,staff_required=True):
    raw=dict(source); errors=[]; roles=defaultdict(set)
    with requests.Session() as s:
        try:
            data=get(s,k,f"projects/{pid}",bearer=True)
            detail=data.get("data",data) if isinstance(data,dict) else None
            if isinstance(detail,list) and len(detail)==1: detail=detail[0]
            if not isinstance(detail,dict) or not company_ok(detail,o) or sid(detail.get("id")) != pid:
                raise APIError("Project detail could not be verified.")
            raw.update({key:val for key,val in detail.items() if val is not None})
        except Exception:
            errors.append("detail unavailable")
        if staff_required:
            try:
                staff,_=paginate(s,k,f"projects/{pid}/staff",{"includeDeleted":"false"})
                for r in staff:
                    if not company_ok(r,o) or (sid(r.get("projectId")) and sid(r.get("projectId"))!=pid):
                        raise APIError("Staff project/company mismatch.")
                    if not active(r): continue
                    person=name(r.get("staff"))
                    for role in r.get("projectRoles") or []:
                        if not isinstance(role,dict) or not person: continue
                        n=normalize(role)
                        if sid(role)==PM_ROLE or "project manager" in n: roles["PM"].add(person)
                        if sid(role)==PC_ROLE or "project coordinator" in n: roles["Coordinator"].add(person)
            except Exception:
                errors.append("staff unavailable"); roles.clear()
    raw.update({"_office":o,"id":pid})
    out=project_row(raw)
    for role,people in roles.items():
        if people: out[role]="; ".join(sorted(people))
    if staff_required and "staff unavailable" not in errors and out["Coordinator"]=="Unknown":
        out["Coordinator"]="Unassigned"
    out["Metadata"]="Partial: "+", ".join(errors) if errors else "Enriched"
    return out

@st.cache_data(ttl=1800,max_entries=12,show_spinner=False)
def enrich_projects(credentials, targets):
    # Key tuple forms a cache partition. No credentials are logged or displayed.
    keys=dict(credentials); out=[]
    with ThreadPoolExecutor(max_workers=4) as pool:
        fs=[pool.submit(enrich_one,o,keys[o],pid,raw) for o,pid,raw in targets if o in keys]
        for f in as_completed(fs): out.append(f.result())
    return out

def complete(audit,o,kind):
    return any(x["Office"]==o and x["Feed"]==kind and x["Result"]=="Complete" for x in audit)

def finance_rows(feeds, audit, asof):
    """Per-project amounts from separate authoritative feeds. No double subtraction."""
    sums=defaultdict(lambda:defaultdict(int))
    invalid=set(); issues=[]
    def issue(o,p,kind,r,msg):
        issues.append({"Office":o,"Project ID":p,"Feed":kind,"Record ID":sid(r.get("id")),"Issue":msg})
    def add(o,p,col,value,kind,r):
        if value is None:
            invalid.add((o,p,col)); issue(o,p,kind,r,"Missing/invalid "+col)
        else:sums[(o,p)][col]+=value
    for kind in ("invoices","payments"):
        for r in feeds[kind]:
            o=r["_office"]; p=sid(r.get("projectId"))
            if not p:
                p="unmatched-"+kind+"-"+sid(r["id"])
                issue(o,p,kind,r,"No project ID; kept separately in company totals.")
            if kind=="invoices":
                if normalize(r.get("invoiceType"))!="invoice":
                    issue(o,p,kind,r,"Non-Invoice or unknown invoice type excluded.")
                    # Missing invoice type cannot be assumed to be harmless.
                    if not normalize(r.get("invoiceType")):
                        for col in FIN_COLS[:4]: invalid.add((o,p,col))
                    continue
                total=cents(r.get("totalAmount")); bal=cents(r.get("remainingBalance"))
                due=d_date(r.get("dueDate"))
                dpd=(asof-due).days if due else None
                ar=max(bal,0) if bal is not None else None
                overdue=None if ar is None else ar if dpd is not None and dpd>0 else 0
                unknown=None if ar is None else ar if due is None else 0
                for col,val in [("Invoiced",total),("Outstanding",ar),("Overdue",overdue),("Unknown due",unknown)]:
                    add(o,p,col,val,kind,r)
                if bal is not None and (bal<0 or (total is not None and bal>total)):
                    issue(o,p,kind,r,"Unusual invoice balance; verify accounting record.")
                if ar and due is None: issue(o,p,kind,r,"Open invoice has no due date.")
            elif kind=="payments":
                if normalize(r.get("transactionType"))!="payment":
                    issue(o,p,kind,r,"Non-payment or unknown transaction type excluded.")
                    if not normalize(r.get("transactionType")):invalid.add((o,p,"Recorded payments"))
                    continue
                amt=cents(r.get("amount"))
                add(o,p,"Recorded payments",amt,kind,r)
    keys=set(sums)|{(o,p) for o,p,c in invalid}
    return sums,invalid,keys,pd.DataFrame(issues,columns=["Office","Project ID","Feed","Record ID","Issue"])

def merge_finance(projects, feeds, audit, asof):
    sums,invalid,keys,issues=finance_rows(feeds,audit,asof)
    rows={ (r["Office"],r["Project ID"]):dict(r) for r in projects }
    all_keys=set(rows)|keys
    master=[]
    for o,p in sorted(all_keys):
        r=rows.get((o,p),dict.fromkeys(PROJECT_COLS))
        if (o,p) not in rows:
            r.update({"Office":o,"Project ID":p,"Project":f"Unmatched financial project {p}",
                      "PM":"Unknown","Coordinator":"Unknown","Service":"Unknown","Status":"Unknown",
                      "Metadata":"No matched project record","Closed":None})
        for col in FIN_COLS:
            r[col]=None if not complete(audit,o,FIN_KIND[col]) or (o,p,col) in invalid else dollars(sums[(o,p)].get(col,0))
        master.append(r)
    return pd.DataFrame(master,columns=PROJECT_COLS+FIN_COLS),issues

def total(df,col):
    return None if col not in df or df[col].isna().any() else float(df[col].sum())

def health_row(r,asof,rules):
    stage=STAGES.get(normalize(r["Status"]),"Other")
    age=days_since(r["Created"],asof); idle=days_since(r["Updated"],asof)
    pre=stage in {"Intake","Pre-Work"}; urgent=normalize(r["Service"]) in URGENT
    new=normalize(r["Status"])=="new"
    mobilize=urgent and pre and age is not None and age>=rules["urgent"]
    stale=idle is not None and idle>=rules["critical"]
    stall=pre and age is not None and age>=rules["prework"]
    closeout=stage=="Closeout" and idle is not None and idle>=rules["closeout"]
    watch=idle is not None and idle>=rules["watch"]
    flags=[new,mobilize,stale,stall,closeout]
    score=2*pre+2*stall+2*watch+int(stale)+int(pre and "self-pay" in normalize(r["Payer"]))
    reasons=[]
    if new: reasons.append("New – first contact/assignment")
    if mobilize: reasons.append("Time-critical service not mobilized")
    if stall: reasons.append(f"Pre-work stalled {age} days since creation")
    if stale: reasons.append(f"No update in {idle} days")
    if closeout: reasons.append(f"Closeout idle {idle} days")
    if watch and not stale: reasons.append(f"No update in {idle} days (watch)")
    missing=age is None or idle is None or stage=="Other" or normalize(r["Service"]) in {"","unknown"}
    if missing: reasons.append("Verify missing or unmapped source fields")
    status="Critical" if any(flags) else "At Risk" if score>=3 or watch else "Needs data" if missing else "Healthy"
    if new: action="Call customer and assign estimator/crew today."
    elif mobilize: action="Escalate approval and mobilize, or document customer delay."
    elif stall: action="Follow up on approval and close the estimate loop."
    elif closeout: action="Verify final file, invoice or collection next step."
    elif stale: action="Contact customer and post a status update."
    elif status=="At Risk":action="Schedule a check-in this week."
    elif missing:action="Verify project status and required fields."
    else:action="Continue normal monitoring."
    return {"Stage":stage,"Days open":age,"Days since update":idle,"Time-critical":urgent,
            "New flag":new,"Mobilization flag":mobilize,"Stale flag":stale,"Pre-work flag":stall,
            "Closeout flag":closeout,"Churn score":int(score),
            "Churn risk":"High" if score>=5 else "Medium" if score>=3 else "Low",
            "Attention reason":"; ".join(reasons) or "No rule triggered","Health":status,
            "Priority score":10*sum(flags)+int(score),"Recommended action":action}

def with_health(df,asof,rules):
    out=df.copy()
    # Closed/unknown-open projects are not risk-scored as if open.
    computed=[health_row(r,asof,rules) if r["Closed"] is False or r["Closed"]==False
              else {"Stage":STAGES.get(normalize(r["Status"]),"Other"),
                    "Health":"Closed" if r["Closed"]==True else "Open status unknown"}
              for r in out.to_dict("records")]
    cols=list(health_row(dict.fromkeys(PROJECT_COLS),asof,rules))
    return pd.concat([out.reset_index(drop=True),pd.DataFrame(computed,columns=cols)],axis=1)

def style():
    st.markdown("""<style>
    .block-container{max-width:1550px;padding-top:2rem;padding-bottom:3rem}
    [data-testid="stSidebar"]{border-right:1px solid rgba(140,150,165,.18)}
    [data-testid="stMetric"]{border:1px solid rgba(140,150,165,.25);padding:16px 14px;
       border-radius:12px;min-height:105px}
    [data-testid="stMetricValue"]{font-size:1.8rem;font-weight:650}
    h1{letter-spacing:-.04em} h2,h3{letter-spacing:-.025em}
    [data-testid="stDataFrame"]{border-radius:10px}
    </style>""",unsafe_allow_html=True)

def metrics(items):
    for c,(label,val,help_) in zip(st.columns(len(items)),items):
        c.metric(label,val,help=help_)

def table(d,cols=None,height=360, key=None):
    if cols is not None:d=d[[c for c in cols if c in d]]
    if d.empty:
        st.caption("No records in this selection.");return
    cfg={c:st.column_config.NumberColumn(c,format="dollar") for c in FIN_COLS+["Recorded payment"] if c in d}
    for c in ("Days open","Days since update","Priority score","Churn score","Days overdue"):
        if c in d:cfg[c]=st.column_config.NumberColumn(c,format="%d")
    st.dataframe(d,hide_index=True,use_container_width=True,height=height,column_config=cfg,key=key)

def plot(fig,height=320):
    fig.update_layout(height=height,margin=dict(l=12,r=12,t=15,b=15),
                      legend=dict(orientation="h",y=-.16),font=dict(size=13),
                      xaxis_title=None,yaxis_title=None)
    st.plotly_chart(fig,use_container_width=True)

def export(df,label,key):
    # Escape spreadsheet-formula prefixes in API-sourced text upon CSV export.
    safe=df.copy()
    for col in safe.select_dtypes(include=["object","string"]).columns:
        safe[col]=safe[col].map(lambda x:"'"+x if isinstance(x,str) and re.match(r"^[\s]*[=+@-]",x) else x)
    st.download_button(label,safe.to_csv(index=False).encode("utf-8-sig"),file_name=key+".csv",
                       mime="text/csv",key=key)

def rank(open_df):
    return open_df.sort_values(["Priority score","Outstanding","Days since update"],
                               ascending=[False,False,False],na_position="last")


def headline_amount(df, col, audit, offices, require_projects=True):
    """Avoid a misleading zero or partial total when a branch feed failed."""
    if any(not complete(audit,o,FIN_KIND[col]) for o in offices):
        return None
    if require_projects and any(not complete(audit,o,"projects") for o in offices):
        return None
    return total(df,col)


def main():
    st.set_page_config(page_title="PuroClean | Project Health",page_icon="📊",layout="wide")
    style()
    common=setting("ALBI_API_KEY")
    creds=tuple((o,k) for o,k in [(o,setting("ALBI_API_KEY_"+o) or common) for o in OFFICES] if k)
    asof=now().date()

    st.title("Project Health")
    st.caption("PuroClean of Wilton | Ridgefield  ·  PuroClean of Greenwich | Stamford")
    if not creds:
        st.info("Add your Albiware API keys in Streamlit Secrets to load live projects.")
        st.code('ALBI_API_KEY_WR = "your WR key"\nALBI_API_KEY_GS = "your GS key"',language="toml")
        st.stop()

    with st.sidebar:
        st.markdown("### Project filters")
        offices=list(dict(creds))
        chosen=st.multiselect("Office",offices,default=offices,
                              format_func=lambda x:x+" · "+OFFICE_NAME[x])
        st.caption("Live Albiware data · "+asof.strftime("%b %d, %Y")+" (ET)")
        if st.button("Refresh data",use_container_width=True):
            load_feeds.clear()
            enrich_projects.clear()
        with st.expander("Risk settings"):
            watch=st.number_input("Stale watch days",min_value=1,max_value=365,value=7)
            critical=st.number_input("Critical stale days",min_value=int(watch),max_value=365,value=max(10,int(watch)))
            prework=st.number_input("Pre-work stall days",min_value=1,max_value=365,value=14)
            closeout=st.number_input("Closeout idle days",min_value=1,max_value=365,value=7)
            urgent=st.number_input("Time-critical grace days",min_value=0,max_value=365,value=1)
        rules=dict(watch=int(watch),critical=int(critical),prework=int(prework),closeout=int(closeout),urgent=int(urgent))

    if not chosen:
        st.info("Select at least one office.")
        st.stop()
    if len(creds)<2:
        st.warning("Only one branch is connected; totals are not company-wide.")
    selected_credentials=tuple((o,k) for o,k in creds if o in chosen)
    with st.spinner("Loading Albiware projects, invoices and payments…"):
        feeds,audit,captured=load_feeds(selected_credentials)
    failed=[x for x in audit if x["Result"]!="Complete"]
    if failed:
        st.warning("Some Albiware feeds could not be loaded. Affected totals are unavailable; see API coverage below.")

    raw=feeds["projects"]
    projects=[project_row(r) for r in raw]
    # Resolve project manager and coordinator accurately using existing Albi staff roles.
    # Closed jobs with receivables are enriched as well, so their debt can be attributed.
    owed={(r["_office"],sid(r.get("projectId"))) for r in feeds["invoices"]
          if normalize(r.get("invoiceType"))=="invoice" and (cents(r.get("remainingBalance")) or 0)>0}
    targets=tuple((r["_office"],sid(r.get("id")),r) for r in raw
                  if closed(r.get("closed")) is not True or (r["_office"],sid(r.get("id"))) in owed)
    if targets:
        with st.spinner(f"Loading assignments for {len(targets)} active / exposed projects…"):
            enhanced=enrich_projects(selected_credentials,targets)
        index={(r["Office"],r["Project ID"]):r for r in enhanced}
        projects=[index.get((r["Office"],r["Project ID"]),r) for r in projects]

    master,issues=merge_finance(projects,feeds,audit,asof)
    if master.empty:
        st.info("No project or finance records were returned.")
        with st.expander("API coverage"):
            table(pd.DataFrame(audit))
        st.stop()

    master=with_health(master,asof,rules)
    open_projects=master[master.Closed.eq(False)].copy()
    with st.sidebar:
        managers=sorted(set(open_projects.PM.fillna("Unknown")) |
                        set(master.loc[master.Outstanding.gt(0),"PM"].fillna("Unknown")))
        pm=st.selectbox("Project manager",["All project managers"]+managers,
                        help="Choose Alejandro Restrepo to see his portfolio.")
        services=sorted(open_projects.Service.fillna("Unknown").unique().tolist())
        service=st.multiselect("Service type",services,default=[])
        health=st.multiselect("Health",list(HEALTH_COLORS),default=[])
        search=st.text_input("Find project",placeholder="Project or customer name")
        details=st.checkbox("Show calculation details",value=False)

    scope=master.copy()
    if pm!="All project managers":
        scope=scope[scope.PM.eq(pm)]
    if service:
        scope=scope[scope.Service.isin(service)]
    op=scope[scope.Closed.eq(False)].copy()
    if health:
        op=op[op.Health.isin(health)]
    if search.strip():
        mask=op.Project.fillna("").str.contains(search.strip(),case=False,regex=False) | op.Customer.fillna("").str.contains(search.strip(),case=False,regex=False)
        op=op[mask].copy()

    if any(not complete(audit,o,"projects") for o in chosen):
        st.warning("Project counts may be incomplete because a selected office's project feed failed.")
    if pm!="All project managers" and master.PM.eq("Unknown").any():
        st.caption("Unknown PM assignments are excluded from the manager-filtered results.")
    missing_status=int(scope.Closed.isna().sum())
    if missing_status:
        st.caption(f"{missing_status} records have unverified open/closed status and are excluded from project-health counts.")

    st.caption(f"Last retrieved: {captured.strftime('%b %d, %Y %I:%M %p ET')} · {', '.join(chosen)} · USD")
    metrics([
        ("Open projects",len(op),"Confirmed open projects matching the filters."),
        ("Critical",int(op.Health.eq("Critical").sum()),"One or more critical workbook risk flags."),
        ("At risk",int(op.Health.eq("At Risk").sum()),"Stale-watch or medium/high churn score."),
        ("Healthy",int(op.Health.eq("Healthy").sum()),"No risk conditions identified."),
    ])
    st.markdown("#### Financial overview · filtered open projects")
    metrics([
        ("Total invoiced",money(headline_amount(op,"Invoiced",audit,chosen)),"Recorded invoice-type totals, not contract value."),
        ("Recorded payments",money(headline_amount(op,"Recorded payments",audit,chosen)),"Recorded payment transactions."),
        ("Outstanding",money(headline_amount(op,"Outstanding",audit,chosen)),"Positive remaining invoice balances."),
        ("Overdue",money(headline_amount(op,"Overdue",audit,chosen)),"Unpaid balances past their recorded due date."),
    ])

    a,b=st.columns(2)
    with a:
        st.markdown("#### Project health")
        hc=op.Health.value_counts().reindex(list(HEALTH_COLORS),fill_value=0).rename_axis("Health").reset_index(name="Projects")
        plot(px.bar(hc,x="Health",y="Projects",color="Health",text="Projects",
                    color_discrete_map=HEALTH_COLORS).update_layout(showlegend=False),height=245)
    with b:
        st.markdown("#### Project stages")
        sc=op.Stage.value_counts().reindex(STAGE_ORDER,fill_value=0).rename_axis("Stage").reset_index(name="Projects")
        plot(px.bar(sc,x="Stage",y="Projects",text="Projects",
                    color_discrete_sequence=["#346486"]),height=245)

    st.markdown("### Open project portfolio")
    st.caption("Sorted by priority score, then receivables. Risk flags follow the workbook's thresholds; verify the actual situation before acting.")
    columns=["Office","Project","Customer","PM","Coordinator","Service","Status","Stage","Days open","Days since update",
             "Health","Churn risk","Priority score","Invoiced","Recorded payments","Outstanding","Overdue",
             "Attention reason","Recommended action"]
    if details:
        columns+=["Job number","Property","Payer","City","Created","Updated","Time-critical",
                  "New flag","Mobilization flag","Stale flag","Pre-work flag","Closeout flag","Churn score","Unknown due",
                  "Project ID","Metadata"]
    q=rank(op)
    table(q,columns,height=540)
    export(q[columns],"Download project health CSV","puroclean_project_health")

    # A closed or unmatched job can still carry receivables. Keep these explicitly
    # apart from the open-project spreadsheet so the owner can see the full exposure.
    with st.expander("Receivables including closed projects"):
        st.caption("Includes all open, closed and unmatched invoice-bearing projects for the selected offices, PM and service scope. Health and search filters apply only to the open-project table.")
        metrics([
            ("Total receivables",money(headline_amount(scope,"Outstanding",audit,chosen,require_projects=False)),"Positive remaining invoice balances in this broader scope."),
            ("Closed project receivables",money(headline_amount(scope[scope.Closed.eq(True)],"Outstanding",audit,chosen)),"Balances from confirmed closed projects."),
            ("Unverified project receivables",money(headline_amount(scope[scope.Closed.isna()],"Outstanding",audit,chosen,require_projects=False)),"Balances not matched to confirmed open/closed status."),
        ])
        balance=scope[scope.Outstanding.gt(0)].sort_values("Outstanding",ascending=False)
        table(balance,["Office","Project","PM","Status","Closed","Invoiced","Outstanding","Overdue"],height=300)
        st.caption("Receivables are amounts owed to PuroClean by customers, not company liabilities owed personally to the owner.")

    with st.expander("API coverage and data exceptions"):
        table(pd.DataFrame(audit),height=240)
        if not issues.empty:
            table(issues,height=250)
        partial=op[op.Metadata.str.startswith("Partial",na=False) | op.PM.eq("Unknown")]
        if not partial.empty:
            st.caption("Incomplete assignment or project detail coverage:")
            table(partial,["Office","Project","PM","Coordinator","Metadata"],height=240)
    st.caption("Read-only dashboard · Project health is rule-based; churn score is a heuristic, not a confirmed customer outcome.")


if __name__=="__main__":
    main()
