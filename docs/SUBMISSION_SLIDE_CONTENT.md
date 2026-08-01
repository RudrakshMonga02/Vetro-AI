# Vetro AI — KSP Datathon 2026 Submission Deck Content

Grounded in what's actually built and live-verified — nothing here is generic filler. Copy each section into the matching slide of the official template. Items marked **⚠ needs your input** are things only you can fill in (identity details, screenshots, video).

---

## 01. Team Details

| Field | Value |
|---|---|
| Team name | TraceTitans |
| Team leader name | ⚠ confirm — likely Rudraksh Monga |
| Team size | ⚠ confirm current roster — a second contributor has since merged RBAC/hotspot-intelligence work, enter your real submission team size |
| Problem Statement | Intelligent Conversational AI for KSP Crime Database |

---

## 02. Brief about the solution

**Vetro AI** is a conversational AI and crime-analytics platform built for Karnataka's State Crime Records Bureau, modeled directly on the official 26-table FIR entity-relationship schema. Investigators ask questions in plain English (or Kannada/Kannalish) and get grounded answers — either real SQL aggregates or semantic search over case narratives — with citations back to real case IDs, not hallucinated summaries, and can have the answer read aloud via server-side text-to-speech.

Beyond chat, it surfaces **criminal networks** (a Cytoscape graph flagging repeat offenders across cases), **crime hotspots** on a clustered map with live spatiotemporal early-warning detection, **district/crime-type trend analytics** with basic forecasting, **sociological breakdowns** of complainant demographics, and **criminology-based offender profiling** — automatic modus-operandi extraction per case plus cross-case MO similarity matching, with a simple case-count risk tier.

Access is **role-based and jurisdiction-scoped**: a Station Officer, District SP, and State DGP see different slices of the same data, enforced at the query layer, not just hidden in the UI. Every AI-generated view cites the data it drew from. Built end-to-end on Zoho Catalyst: Data Store, QuickML LLM Serving, Cache, AppSail, and Slate — deployed and verified live, not a local-only demo.

---

## 03. Opportunities

**a. How different is it from other existing ideas?**
Most "police chatbot" concepts stop at natural-language-to-SQL. Vetro goes further on four fronts most don't attempt: (1) real criminal-network graph analysis with cross-case repeat-offender detection, built purely from name-matching — no biometric or ID infrastructure required; (2) MO-based similarity linking, the one signal that can connect two unsolved cases sharing zero accused in common; (3) live spatiotemporal early-warning detection that flags an emerging cluster of incidents against its own 28-day baseline, not just a static heatmap; (4) every AI claim carries a citation back to its source data, so explainability isn't a bolt-on, it's structural.

**b. How will it solve the problem?**
Maps directly onto all 10 numbered asks in the KSP problem statement: conversational interface (with follow-up context, PDF export, and voice output), criminal network & relationship analysis, crime pattern & trend analytics, sociological crime insights, criminology-based offender profiling, investigator decision support (leads + case timelines), crime forecasting, explainable AI, and secure, jurisdiction-scoped role-based access — a Station Officer literally cannot query another district's cases, enforced in every repository query, not just a UI-level restriction.

**c. USP of the proposed solution**
Grounded, explainable, network-first investigative reasoning — not a generic RAG chatbot re-skinned for police data. Repeat-offender and MO-similarity detection surface leads a keyword search never would, and jurisdiction-scoped access means the same platform is safe to roll out from station level up to state level without separate builds.

---

## 04. List of features offered by the solution

- **💬 Conversational Chat** — Multi-session investigation threads, context-aware follow-ups, English/Kannada/Kannalish, streamed answers, client-side PDF export, real case-ID citations, optional voice output.
- **🕸️ Network Graph** — Per-case victim/accused/arrest graph; repeat offenders flagged directly on the node; aggregate view of every repeat offender and the cases linking them.
- **🗺️ Hotspot Map & Early Warning** — Every case plotted with real marker clustering and heat-density view, crime-type/time-of-day/season filtering, live spatiotemporal anomaly detection that flags emerging clusters against a 28-day baseline, one-click drill-through into that case's network graph.
- **📈 Trends & Forecasting** — District/crime-type breakdowns, monthly trend charts, simple linear forecasting, sociological (complainant-demographic) breakdown.
- **🎯 Offender Profiling** — Repeat-offender list with a count-based risk tier, per-case MO extraction via a grounded LLM call, cross-case MO-similarity matching.
- **🧭 Decision Support** — Chronological case timelines, structural investigative leads (cross-case links + similar open cases), optional LLM-summarized next steps.
- **🔐 Role-Based Access Control** — Three-tier officer roles — Station Officer, District SP, State DGP — each scoped to their own jurisdiction. Enforced as a WHERE-clause filter inside every repository query, not a client-side UI restriction: a wrong or mismatched jurisdiction denies access outright rather than silently showing unrestricted data.
- **🔊 Voice Output** — Server-side text-to-speech renders any chat answer as spoken audio in English or Kannada, for hands-free or accessibility use in the field.

---

## 05. Process flow diagram / Use-case diagram

*(Diagram omitted here — see the published artifact or regenerate from the app's actual request flow: Investigator → officer role/jurisdiction check → Chat / Network Graph / Hotspot Map / Offender Profiling, each hitting the Catalyst Data Store through jurisdiction-scoped queries; chat additionally routes through a SQL-vs-semantic-search strategy into Catalyst QuickML for the grounded answer, with optional voice output.)*

---

## 06. Wireframes / Mock diagrams (optional)

**Your action:** the fastest real "wireframe" here is a screenshot of the live app itself — open [vetro-ai.onslate.in](https://vetro-ai.onslate.in), screenshot 2–3 tabs (Chat + Network Graph are the strongest), and drop them in. Since this section is optional and you already have a working prototype, consider skipping it in favor of spending that space on real screenshots in the "Snapshots" slide instead.

---

## 07. Architecture diagram of the proposed solution

*(Diagram omitted here — see the published artifact or regenerate: React/Vite (Catalyst Slate) → HTTPS+CORS → RBAC middleware → API layer → Service layer → Repository interface (jurisdiction-scoped queries) → Catalyst Data Store / QuickML / Cache, with a local-dev-only fallback path to Postgres for conversation history and ChromaDB for semantic search.)*

---

## 08. Technologies used in the solution

| Layer | Technology |
|---|---|
| Frontend | React 19, Vite, Tailwind CSS, Cytoscape.js (network graph), React-Leaflet + Leaflet.heat (hotspot map/density), Recharts |
| Backend | FastAPI (Python 3.13), Uvicorn, SQLAlchemy, gTTS (server-side voice output), Docker |
| Database | Catalyst Data Store (primary, live) — Postgres/Supabase (local dev + conversation history) |
| AI / LLM | Catalyst QuickML (GLM 4.7 Flash) — Gemini + ChromaDB (semantic-search fallback) |
| Caching | Catalyst Cache |
| Access control | Jurisdiction-scoped RBAC middleware (Station / District / State officer roles) |
| Deployment | Catalyst AppSail (backend, custom Docker runtime), Catalyst Slate (frontend) |

---

## 09. Catalyst Services used in the solution

| Service | How it's used |
|---|---|
| Data Store | Primary database — full 26-table FIR schema plus a Unit table for jurisdiction lookups, 7,154 rows across 21 tables migrated, queried live via ZCQL with jurisdiction-scoped WHERE clauses for RBAC |
| QuickML (LLM Serving) | GLM 4.7 Flash powers every chat answer and MO-extraction call |
| Cache | Caches analytics/sociology/offender-profiling results, keyed per officer's jurisdiction scope — ~10× measured speedup on repeat queries |
| AppSail | Backend hosting — FastAPI app deployed as a custom Docker runtime |
| Slate | Frontend hosting for the React/Vite client |
| Authentication (Authorized Domains) | CORS whitelisting between the Slate frontend and AppSail backend |

---

## 10. Estimated implementation cost (optional)

Built entirely within Catalyst's free developer-tier credits (claimed via the datathon's Catalyst promotion) — no additional infrastructure spend. At production scale, ongoing cost would be Catalyst's standard usage-based pricing for Data Store, QuickML, Cache, AppSail, and Slate, sized to KSP's real request volume.

---

## 11. Snapshots of the prototype

**Your action:** open [vetro-ai.onslate.in](https://vetro-ai.onslate.in) and screenshot each of the 5 tabs — Chat, Network Graph, Hotspot Map, Trends, Offender Profiling. Consider also capturing the same Hotspot Map view logged in as different officer roles to visually demonstrate jurisdiction scoping. These are your strongest slides since everything shown is real, live data, not mockups.

---

## 12. Prototype Performance report / Benchmarking

**Headline metrics:** 1,000 seeded FIR cases across 31 districts · 7,154 rows migrated across 21 tables, 0 failures · ~10× Cache speedup, measured live

| Metric | Result |
|---|---|
| Analytics endpoint, cold vs. cached | 5.56s → 0.54s |
| Chat answer accuracy check | correct exact case counts, correct district ranking |
| CaseRepository methods verified live | 18 / 18 |
| Data migration success rate | 7,154 / 7,154 rows |
| RBAC jurisdiction isolation | verified — cross-district/cross-station access denied; State/District/Station scoping all correct |

---

## 13. Links

| | |
|---|---|
| GitHub Repository | [github.com/RudrakshMonga02/Vetro-AI](https://github.com/RudrakshMonga02/Vetro-AI) |
| Demo Video (3 min) | ⚠ record a walkthrough of Chat → Network Graph → Hotspot Map → Offender Profiling, then link it here |
| Deployed — Frontend | [vetro-ai.onslate.in](https://vetro-ai.onslate.in) |
| Deployed — Backend | [vetro-ai-backend-…catalystappsail.in/docs](https://vetro-ai-backend-50043813488.development.catalystappsail.in/docs) |

---

## 14. Additional Details / Future Development

**a. Production-grade officer authentication**
Jurisdiction-scoped RBAC (Station Officer / District SP / State DGP) is live and enforced at the data layer today; the remaining gap is swapping the current demo header-based officer identity for Catalyst Authentication-backed SSO/JWT verification of who an officer actually is.

**b. Unify conversation history onto Data Store**
Chat history currently lives on Postgres for pragmatic reasons — moving it to Catalyst Data Store would make the whole platform single-backend.

**c. Kannada voice input**
Text-based Kannada/Kannalish support and server-side voice output both exist today; voice input (speech-to-text) via Catalyst Zia Services is the natural next step.

**d. Catalyst QuickML RAG for document-level explainability**
Currently early-access gated; the ChromaDB + Gemini-embedding pipeline is the working fallback and would be swapped in once access is available.

**e. PDF report generation server-side**
Chat export is currently client-side; Catalyst SmartBrowz would enable richer server-generated investigation reports.
