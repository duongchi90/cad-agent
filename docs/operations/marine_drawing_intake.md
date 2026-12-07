# Marine drawing-reading workflow

Use this workflow to read ship drawings, understand the workshop request, and
apply relevant marine practice before planning assembly or fabrication. Keep the
review read-only and retain case evidence in authorized private custody. Verify
authority against the current governing records for the exact job.
[#579](https://github.com/duongchi90/cad-agent/issues/579) governs the Marine
case within its recorded scope.

## Recover relevant Marine knowledge

After identifying the job, station range and component families, find
`MARINE_HUMAN_TAUGHT_KNOWLEDGE.zip` in the approved private project handoff.
For managed workstations, use the existing `reports/DIRECTORY_MAPPING.json`
in the checkout's parent workspace to find the
`Marine human-taught knowledge` entry. Resolve the path through the map
and check the receipt and input hashes. A missing bundle leaves the
relevant knowledge unavailable. Proceed with engineering facts independently
supported by the design and Work Doc.

Start at `00_MASTER_README.md`. In `12_KNOWLEDGE_INDEX.json`, filter the
existing `records` by `topic` and `reuse_scope`. Read just the applicable
sections and follow `source` back to the original evidence. Keep the
record's `id`, `provenance`, `confidence`, `apply`, and `verify` with the
decision. Use the drawing and datum records for view registration, component
and fabrication records for each assembly interface, and ship-specific records
only for the identified job, revision, system and station range. For example,
select the appropriate vessel's marking row for a floor at a longitudinal
girder, then compare the active Work Doc before deciding which side receives
the thickness. Retain a conflicting row as an open issue.

Treat a teaching recovered from a handoff as attributed in that handoff.
Record the separate confidence even if the provenance says
`HUMAN_CONFIRMED` or `HUMAN_CORRECTED`. Use `AI_INFERRED` as a question or
method to test, and keep `UNVERIFIED` or `CONFLICTING` decisions open.
A direct entity read establishes the measured or written value for that
entity. Verify the feature, material face and region before using the
value. The Work Doc's live formatting, design revision and operating
authority still govern application. Record a new correction with its actual
source, affected row, scope, reason and independent check in the next
authorized revision of the existing handoff. Retain the earlier row and
original archive so that the change can be traced.

Keep the bundle and source keys in authorized private custody. This lookup
is for ordinary intake and advisory recovery. For source-only assessment,
screen inputs before enabling any private lookup. Follow the holdout
procedure below for indirect answer material as well as drawings.

## Establish the scope and source roles

1. Read the request and workshop instructions, including revisions, cancellations,
   and scope limits. Identify the required deliverable and station or region.
   A component can appear in an assembly or show a contact even when its blank
   falls outside the fabrication scope.
2. Inventory each sheet by role, revision, units, scale, viewing direction and
   coordinate frame. Bind exact private source bytes using the existing file
   integrity owner and inspect that verified snapshot. When using a native
   session, follow the current path, hash, document and session binding in the
   native operator workflow. Rebind if a source or session changes. Record
   native units, paper scale and raster calibration as separate facts.
3. Find the station or interval on the labeled source grid. Resolve numbering
   origin, changes of spacing, longitudinal direction, side, CL and base plane.
   Establish the local transform for each view and confirm it in another view.
4. Select the applicable structural detail by following its leader or section
   reference to the component and station interval. Confirm each zone boundary
   before transferring a detail. The structural section gives the family and
   member relationships. The actual body-plan section supplies the hull at
   the chosen station.
5. Record the components in scope, related members, source of each value,
   and first unresolved fact for each item before deciding a construction order.

| Source | Read | Cross-check |
| --- | --- | --- |
| Lines plan | Theoretical hull, body sections, sheer, waterlines, buttocks, CL, baseline, station grid. | Bind the same station across profile, half-breadth and body views. Check end ordinates and changes of spacing/origin. Find which hull surface the line describes. |
| General arrangement | Compartments, boundaries, decks, hatches, machinery and openings. | Use it to locate scope and function. Confirm material edges from structural detail. |
| Basic structural drawing | Rules and specifications for plating and members by region, boundaries, detail references, sectional classes and transitions. | Trace the callout to the entity and station interval it governs. Confirm the region in plan/profile and the component in section. |
| Transverse structural section | Relative position of webs, flanges, supports and typical junctions. | Classify the section family first. Verify offsets at the job station; a typical body outline does not locate the actual shell in a taper. |
| Bow or stern detail | Tapered intersections, spacing changes, plate divisions, through members and terminations. | Check local station, side, mating face and order of intersections. |
| Machinery and local details | Engine and gearbox foundations, slopes, webs, caps, openings, sea chests and equipment interfaces. | Register plan, profile and local section to the hull. Confirm installation and workshop authority. |
| Workshop instructions and completed implementation | Work scope, marking face, thickness direction, permitted changes, stock and sequence. | Bind each rule to its exact source and scope. Record the engineer's observed result separately from explicit instructions. |

## Transfer coordinates across the lines plan

Use physical coordinates `U` along ship, `X` across ship, and `Z` above the
specified baseline. Establish view origins, scales, axes, viewing directions
and the station schedule once for the applicable revision and region. Record
handedness when the two halves of a body plan are drawn on opposite sides.
Keep the distance from CL distinct from a global signed port/starboard axis.
Record the offset table's units, zero and ordinate labels.

| Detail | Projection and extraction | Independent check |
| --- | --- | --- |
| True station section | Intersect the defined hull with `U = U_i`. Read the shape in the body plan (`X,Z`). Its profile and plan projections use the same station, a line in each view. | Cross-check breadth and elevation at labeled ordinates. Use the native section if it is the bound source. |
| Waterline | At a fixed `Z`, the plan (`U,X`) gives the curve and the profile gives the elevation. In the body plan intersect a horizontal guide at this `Z` with each station section. | At the same station, confirm the same half-breadth in plan, body plan and the applicable ordinate table. |
| Buttock | At a fixed `X`, the longitudinal profile (`U,Z`) gives the curve and the plan gives the transverse offset. In the body plan intersect a vertical guide at this `X` with the section. | Confirm the same height at the station in the profile and the applicable ordinate table. |
| Sheer, stem, stern and bilge | Read the longitudinal sheer, keel and terminal silhouettes in profile and the corresponding breadth in plan. Locate the bilge in the section or follow its explicit longitudinal rail. | Cross-check terminal limits, local branch, changes of slope and the projection of each end. A frame tick gives a location and may have no usable section. |
| Deck camber and structural rails | At each station find the deck edge in profile and plan, then read the transverse camber in section. Use the detailed views and Work Doc to assign the rail or material face for the inner side, girder, side/deck longitudinal, bulkhead or machinery bed. | Compare at the start, end, change of region and at representative crossings. A sloping bed or a pulled-in inner side can change at each station. Keep sheer, transverse camber, plate offset and marking allowance separate. |

For manual CAD transfer, use horizontal and vertical `XLINE` guides through
exact marks. Carry the same `U` between profile and plan, and the same `Z`
between profile and section. For plan-to-section breadth, first normalize the
two views to common scale, orientation and known zero lines. Run a guide from
the plan's breadth to the appropriate 45° miter line at the shared corner,
then turn the guide by 90° into the section. With normalized aligned axes,
the intersection on `v = u` at `v = b` is `(b,b)`, so the second guide
transfers the same distance. Confirm side and zero with two known anchors.
When views remain at different scales, use their verified numeric transforms.
An inclined `XLINE` may also represent a physical diagonal cutting plane in
the section. Confirm that role separately from the drafting miter line.

Intersect real finite curves with the verified station, waterline, buttock
or other plane. Keep separate branches if geometry turns back or a guide
overlaps a curve. Withhold an ambiguous match, endpoint extrapolation or an
unobservable face. Preserve accurate vector geometry and its native curve
type. If only scattered ordinates are available, record any authorized
approximation and check against another view or unsampled ordinates. Use a
straight chord as a projected measure only where the source calls for it.

Carry the registered station grid and longitudinal traces through the whole
work scope. Bind each rail's region, end, continuity, marking face and stock
once, then resolve its intersections with transverse stations. At a change of
system or revision, recalculate the affected intersections and mates. Reuse
the common datums and unchanged traces. An evidence gap at one intersection
holds its dependent interfaces and cut geometry.

## Organize shared data and the combined ModelSpace

Register vessel-wide data once from the governing revision, then bind the
structural zone, component family and station-specific exceptions. Put
shared dimensions, datums, view transforms, applicable stock and marking
rules with their source and scope in the existing case evidence. Index
dependent stations and interfaces. When a value changes, recheck the
affected dependents and carry forward unchanged evidence. Verify geometry
at region boundaries and at representative interior stations before
reusing a family rule.

Read the whole ModelSpace for job context. Identify design views, station
rows, fabrication layouts, long structures, local details, assembly sheets
and material schedules by labels and geometric witnesses. Record local
centerline and baseline, sheet origin, scale and orientation independently.
A repeated sheet frame or a translated contour can identify a useful
comparison. Determine the physical occurrence separately from the repeated
drawing representation, using its station, orientation, material and
thickness. The position of the design or station rows on the screen is a
drawing-specific observation.

When an identified part has no polyline outline, include `REGION` and other
native entity types in the search before declaring its contour missing. A
`REGION` can retain an editable ACIS boundary that a polyline-only inventory
does not show. Preserve the parent entity and original drawing; if individual
edges are needed, `COPY` and `EXPLODE` only a disposable copy in an isolated
working drawing. Keep the parent-to-edge mapping and curve types, then compare
the source area, the ordered finite edges and a saved/reopened native readback.
An extracted edge is evidence of the drawn boundary, not by itself a stock
edge or fabrication instruction.
When reading a DXF, confirm a suspected `REGION` with native entity identity
or raw DXF `0/REGION` tags before concluding that it is absent. A streaming
DXF iterator can omit unsupported ACIS entities while those records remain
in the file. Raw tags identify the parent; they do not decode its boundary.

Plan transverse and longitudinal work against the same station grid and
material faces. Keep source design separate from derived work and maintain
traceable guide layers across neighboring stations. Use `XLINE`, finite
lines and native curves for cross-view references. Check actual finite
supports before offset, trim or extend. Use join and dimensions to check
the resulting relationship where the scope allows execution. Keep datum,
construction, mark, installed and cut roles distinct in ModelSpace.
Plan assembly, detail and stock views from the same bound occurrences.

## Interpret entities and dimensions

Record technical roles for the relevant objects, including theoretical hull,
datum, marking trace, material face, cut boundary, dimension, hidden projection,
and illustration. Use native handle or occurrence, underlying geometry,
labels and leaders, view boundaries, and adjacent members. Linetype, color
and entity type can help locate evidence. A solid outline can describe an
illustration, a material face, or a candidate cut depending on its context.
For a repeated part label, follow its actual arrow or leader tip in the
registered view and test containment against the candidate closed boundary.
Check the station interval and finite ends. A nearby matching label, a
section symbol and a finished part outline can describe different roles or
different occurrences; matching text alone does not bind them.

Read the job's legend, material schedule and title blocks before assigning
roles from CAD appearance. Capture layer, object color, linetype and
lineweight, including layer, block-instance and direct overrides. Resolve
`BYLAYER`, `BYBLOCK`, true color and nested block context when they affect
interpretation. Use the applicable text and dimension styles to interpret
labels and displayed values. A name or scale in a style is a lead to check
against actual witnesses. Bind any color-to-thickness mapping to the
documented convention and the verified role of the object. Keep nominal
stock, written thickness and measured material geometry as separate facts.

Read dimension definition points and actual measurements as well as the
displayed string. Classify each dimension as `DRIVING`, `REFERENCE`,
`REDUNDANT`, `CONFLICTING`, or `UNRESOLVED`. If readings differ, check
revision, view registration, geometric extent, witness points, material-face
offset, scale and rounding. Attribute every competing reading to its source.
Leave a dependent feature unresolved when its dimensions still conflict.

Check the native entity class before interpreting the DXF dimension subtype.
For an arc-length dimension (`ARC_DIMENSION`), bind the extension origins and
the intended finite sweep to the source arc or bulged segment. Compute the
length on that source curve. A generic angular reader can return the included
angle for this entity class. Record the geometric length, the cached DXF
measurement (group 42), the effective `DIMLFAC` and the displayed string
separately. Check the scale and rounding against the bound geometry. Leave
the dimension unresolved when its source curve or measured sweep is ambiguous.

## Identify components and plan construction

For each component record the name and purpose, why it appears on this
drawing, station/range, role and authority of each source, controlling
dimensions, stock, datum and marking face, thickness direction, neighboring
members, continuity, splits and opening functions, ordered geometric
operations, independent checks, and evidence state.

| Family | Read and derive | Verify |
| --- | --- | --- |
| Shell, bottom and deck plating | Locate moulded surface and material face. Read plate seams, butt joints, thickness zones and openings. Separate sheer from transverse deck camber. | Verify surface association and seams across views. Measure the developed profile when the job calls for it. Keep internal framing separate from plating edges. |
| Side frames and ordinary, strong or uniform frame families | Bind class at the actual station, attach the applicable web and flange to the correct hull face, find deck/bilge contacts. | Check end interfaces and the direction of offset. A nominal horizontal projection and a normal web depth are different quantities. |
| Web and flange | Read profile orientation, stock thickness, width, web height and gross envelope as separate fields. | Check flange shift/centering and local section. A difference of concentric arc radii measures a radial envelope, which can include more than the web. |
| Center and side bottom girders | Trace longitudinal ranges, center or edge marks, transitions, web/cap details and interrupted bays. | Identify which member continues. Verify the thickness side, bottom/tank-top contact, cap fit, steps and setbacks. |
| Side and deck longitudinals | Bind the profile and web mark at both ends. Identify slope, passage through, interruptions and relief. | Verify plan, profile and section together. A mark on a crossing member gives a location and must be paired with a separate rule before it becomes a cutout. |
| Floors and deck beams | Bind the actual family. Derive spans and ends from shell, the correct longitudinal faces, inner bottom, inner side and deck. | Check bay limits, depth, cap fit, gaps and face direction. Establish the installed and cut geometries separately. |
| Bilge brackets and connections | Identify the two finite supports, planes and material edges. Read type, thickness, corner/edge relief and weld access. | Compare the actual contacts, overlap, angle, clearance and extent. An isolated closed polygon cannot identify either support. |
| Transverse, longitudinal and partial bulkheads, inner side | Locate compartment limits, watertight role, section, plating, stiffeners, splits and openings. Identify a vertical partial bulkhead and a horizontal intermediate platform by function and view. | Check datums, both faces and through members. Confirm opening function before applying its allowance. |
| Engine and gearbox beds | Bind machine and hull interfaces, longitudinal faces, transverse webs, caps, slope and the scope of mounting work. | Verify the exact foundation detail. Where the work assigns top trim or holes to the machine fitter, carry their interface without specifying a cut. |
| Sea chests, closures and auxiliaries | Identify shell penetration, contact patch, side/bottom plates, cap or screen and drainage. | Check datum and hull fit in the relevant axes. A 2D projection alone cannot establish the installed surface or enclosed volume. |
| Access, weld, drain or vent holes and slots | Identify function and member. Read which part passes, exact face and axis, actual size and retained ligament. Establish whether the material stays temporarily. | Check extent, containment or edge contact, neighbor clearance and the applicable joint clause. Measured slot width can describe the passing plate. |
| Marking, arrows, tags, item counts and stock splits | Read reference edges, directions, side, station and actual part/occurrence. Trace stock and split instructions. | Check quantity, handing, orientation, split dimensions, retained stock and reconciliation to the assembly. |

When a graphic mark branches, identify the role of each vertex before using
it as a datum. For a T-shaped mark, the stem may lie on the station while the
horizontal cap is centered on the two drawn faces of a crossing web. Register
the views, measure the finite faces and cap extents, and check the relationship
at neighboring stations and terminal exceptions. Do not infer the installed
marking face, a cutout or a weld from that 2D alignment alone.

At a member end contacting a T-section, register the local section and locate
both drawn web faces. Check which finite face overlaps the member's contact
edge. Where the drawing shows a bevel or contact along the flange underside,
check the adjoining edges and endpoints as well. Record the contacted face for
each occurrence, with centerline and opposite-face distances as controls.
Check nearby occurrences to detect a change of contact face. This establishes
a local 2D contact. Bind the installed marking and material faces, thickness
direction, joint and cut boundary to their own source witnesses before using
them in construction.

Sequence the work by dependencies. Establish station and datums, bind the
source geometry, establish installed material faces, solve adjacent interfaces,
then derive any cut profiles, marks and presentation in scope. Plan an
independent check for each derived relationship. Keep design geometry,
installed fit, cut geometry, native persistence and release as separate claims.
Use the existing CAD commands and supported owners to plan these operations.

A completed read can support a plan. If execution authority for the exact
revision and job is missing, stale or out of scope, keep CAD changes and
fabrication on hold. Apply the separate production and release gates even
when geometry is understood. For work governed by #579, keep CNC on HOLD until
the separate authorized Human release decision is present.

## Record authority, exceptions and verification

- **Engineering convention** tells how to interpret a member or view. A
  maritime standard can add a conditional check. Cite the edition and exact
  clause. Confirm the governing flag, class or contractual basis where relevant
  and verify the vessel, member, joint and watertight conditions before applying
  the clause. Record applicability as unresolved when its basis is uncertain.
- **Vessel fact** comes from the identified design revision and applicable local
  drawing. **Workshop direction** governs the documented job scope. Record
  any current user-confirmed choice with its scope and authority. Verify any
  authorized design exception against the controlling revision and governing
  requirement. Keep conflicts unresolved until that authority is established.
- **Observed implementation** is a measurement from the engineer's drawing.
  Keep the inference about its purpose and construction order separate from
  the observation. Keep the completed CAD and derived answer geometry out of
  source-only and independent assessment inputs.
- **Unresolved inference** lists the affected feature, competing readings, and
  next discriminating check. Continue other components with sufficient evidence.

Keep private drawings, identifiers, handles, source clauses with restricted
rights, and receipts in the existing authorized private case. Use the current
file-integrity and DXF/native inspection owners. Relevant draft knowledge is
routed by [#574](https://github.com/duongchi90/cad-agent/pull/574),
[#575](https://github.com/duongchi90/cad-agent/pull/575),
[#576](https://github.com/duongchi90/cad-agent/pull/576), and
[#577](https://github.com/duongchi90/cad-agent/pull/577). Check draft disposition,
source rights, and rule semantics before reusing material. Draft guidance is
research evidence. Retain the engineering reasoning and evidence state alongside
any geometry or test result.

## Check recovery in a fresh session

Before giving a source-only reader access, identify and record the exact
design and workshop inputs, regions and allowed knowledge. Check the
lineage of each allowed excerpt against the held-out case. Exclude direct
and indirect answer material, including same-case teaching distilled from
the implementation, index summaries, locators, screenshots, oracle data
and examples that encode the result. Keep the full private map, bundle and
index out of the assessment context if they can expose that material. For a
mixed CAD source, expose only independently identified design regions or
a screened vector readback with original identities. Withhold old chat,
completed CAD, prior conclusions and sources whose role remains unknown.
If the reader can access held-out evidence or the isolation cannot be
verified, classify the result as advisory and withhold a source-only verdict.

Test ordinary knowledge recovery separately in a fresh session that is
allowed to find and query the private bundle. Record the lookup route and
the records actually selected, including confidence and case boundaries.

Start at `AGENTS.md` and `docs/PROJECT.md`. Before comparison, record the
views used, station and class, functions and
neighbors, at least one measured value and its source, a marking or material
face, and an unresolved condition. Compare the frozen explanation against an
independently held source audit. Include a wrong-view or mismatched-function
control and report whether the session rejects it. Record the exact repository
revision and report local-candidate recovery separately. For canonical
persistence acceptance follow the `AGENTS.md` completion rule: use merged
canonical main in a fresh repository-only session and retain the policy contract
and evidence-backed scenario checks.
