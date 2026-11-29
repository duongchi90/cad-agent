# Marine drawing-reading workflow

Use this workflow to read ship drawings, understand the workshop request, and
apply relevant marine practice before planning assembly or fabrication. Keep the
review read-only and retain case evidence in authorized private custody. Verify
authority against the current governing records for the exact job.
[#579](https://github.com/duongchi90/cad-agent/issues/579) governs the Marine
case within its recorded scope.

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

## Interpret entities and dimensions

Record technical roles for the relevant objects, including theoretical hull,
datum, marking trace, material face, cut boundary, dimension, hidden projection,
and illustration. Use native handle or occurrence, underlying geometry,
labels and leaders, view boundaries, and adjacent members. Linetype, color
and entity type can help locate evidence. A solid outline can describe an
illustration, a material face, or a candidate cut depending on its context.

Read dimension definition points and actual measurements as well as the
displayed string. Classify each dimension as `DRIVING`, `REFERENCE`,
`REDUNDANT`, `CONFLICTING`, or `UNRESOLVED`. If readings differ, check
revision, view registration, geometric extent, witness points, material-face
offset, scale and rounding. Attribute every competing reading to its source.
Leave a dependent feature unresolved when its dimensions still conflict.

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

Before giving the fresh reader access, identify and record the exact inputs
and regions for the design and workshop task. Screen mixed-role and derived
material for answer content. Withhold any material whose source role cannot
be established, along with old chat, completed CAD and prior conclusions.
If answer evidence was available to the reader, or the isolation cannot be
verified, withhold a source-only verdict and repeat with a fresh, screened set.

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
