import math
from dataclasses import replace
import os
from pathlib import Path

import numpy as np
import pytest
import trimesh

from gooslicer import supports as S
from gooslicer.scene import Part, rotation_matrix

ROOT = Path(__file__).parent.parent
INSTALL = Path(os.environ.get("GOOSLICER_SATELLITE_DIR", "/nonexistent"))


def _lifted(mesh, lift=5.0):
    m = mesh.copy()
    m.apply_translation([0, 0, lift - m.bounds[0][2]])
    return m


def _tee():
    return trimesh.boolean.union([trimesh.creation.box((4, 4, 6)),
                                  trimesh.creation.box((12, 4, 2), trimesh.transformations.translation_matrix((0, 0, 4)))],
                                 engine="manifold")


def test_defaults_equal_p4_spec():
    p = S.SupportParams()
    # 06-support-hollow-defaults-spec.md §1, EVO 30-60 column and raft row
    assert (p.critical_angle, p.anchor_dis, p.anchor_dis_border, p.border_offset) == (50, 2, 2, 0.5)
    assert (p.tip_top_width, p.tip_bottom_width, p.tip_length, p.tip_ball_diameter, p.tip_in_part) == (0.32, 0.6, 1, 0.35, 0.1)
    assert (p.pillar_top_width, p.pillar_bottom_width, p.poly_edges) == (0.7, 0.7, 16)
    assert (p.diamond_angle, p.diamond_width, p.edge_width) == (60, 7, 0.8)
    assert (p.raft_height, p.raft_offset, p.raft_slot_angle) == (0.5, 1, 60)
    assert (p.hole_radius, p.hole_interval, p.hole_edges, p.lift) == (1, 3, 12, 5)
    assert not p.plat_connect and p.inner_support
    assert S.SupportParams.from_dict(p.to_dict()) == p


@pytest.mark.skipif(not (INSTALL / "resources/script/common").is_dir(), reason="needs GOOSLICER_SATELLITE_DIR")
def test_params_from_real_templates():
    from gooslicer.support_defaults import load_templates
    ts = {t.name: t for t in load_templates(INSTALL / "resources/script/common")}
    assert S.SupportParams.from_template(ts["EVO_30-60mm"]) == S.SupportParams()
    p = S.SupportParams.from_template(ts["EVO_0-30mm"])
    assert (p.critical_angle, p.anchor_dis, p.tip_top_width, p.pillar_top_width) == (37, 1, 0.25, 0.8)
    assert p.plat_connect and (p.plat_connect_radius, p.plat_connect_height) == (pytest.approx(0.7), pytest.approx(0.3))


def test_tee_auto_support_no_islands_watertight():
    m = _lifted(_tee())
    p = S.SupportParams()
    assert len(S.unsupported_islands([m])) >= 1          # the lifted part itself floats
    contacts, res, islands = S.auto_support(m, p)
    assert islands == [] and res.mesh.is_watertight
    assert S.unsupported_islands([m, res.mesh]) == []
    # contacts under the post bottom and under both slab wings; spacing ≈ anchorDis
    pts = np.array([c.point for c in contacts])
    assert (pts[:, 0] < -2.5).any() and (pts[:, 0] > 2.5).any()
    z0 = m.bounds[0][2]                                  # post bottom; wing undersides 6 mm higher
    assert np.all(np.isclose(pts[:, 2], z0, atol=1e-6) | np.isclose(pts[:, 2], z0 + 6, atol=1e-6))
    # every tip end is below its contact; ground pillars stand on the raft top
    for pl in res.pillars:
        assert pl.tip_end[2] < pl.contact.point[2]
        if not pl.on_model:
            assert pl.foot[2] == pytest.approx(p.raft_height)
    lo, hi = res.mesh.bounds
    assert lo[2] == pytest.approx(0.0, abs=0.02)


def test_raft_outline_and_holes():
    p = S.SupportParams()
    big = _lifted(trimesh.creation.box((30, 30, 2)))
    _, res, islands = S.auto_support(big, p)
    assert islands == []
    ground = [pl for pl in res.pillars if not pl.on_model]
    outline = S.raft_outline(ground, p)
    feet = np.array([pl.foot[:2] for pl in ground])
    # convex hull of the feet grown by platOffset + pillar radius (arc.goo: within 1%)
    from shapely.geometry import MultiPoint
    assert outline.area == pytest.approx(MultiPoint(feet).convex_hull.buffer(1.35).area, rel=0.01)
    assert res.raft_holes > 0
    # raft is platHeight thick: the support body below z = 0.5 is just the raft
    import manifold3d as m3
    from gooslicer.hollow import to_manifold
    sec = to_manifold(res.mesh).slice(0.25)
    def signed_area(q):
        q = np.asarray(q)
        return 0.5 * float(np.sum(q[:, 0] * np.roll(q[:, 1], -1) - np.roll(q[:, 0], -1) * q[:, 1]))
    holes = [q for q in sec.to_polygons() if len(q) >= 3 and signed_area(q) < 0]
    assert len(holes) == res.raft_holes
    r = [np.linalg.norm(np.asarray(q) - (np.asarray(q).min(0) + np.asarray(q).max(0)) / 2, axis=1).max()
         for q in holes]
    assert np.allclose(r, p.hole_radius, atol=0.01)


def test_tips_share_spaced_columns_between_raft_holes():
    """Close tips share columns no closer than column_spacing (or the tight fallback); the
    columns stand on the spots between holes of one even grid, and every hole is kept."""
    from scipy.spatial import cKDTree
    p = S.SupportParams()
    big = _lifted(trimesh.creation.box((30, 30, 2)))
    contacts = S.detect_contacts(big, p)
    planned = [pl for pl in S.plan_pillars(big, contacts, p)[0] if not pl.on_model]
    res = S.build_supports(big, contacts, p)
    assert res.mesh.is_watertight
    ground = [pl for pl in res.pillars if not pl.on_model]
    assert len(ground) == len(planned) and res.trunks < 0.6 * len(planned)
    feet = np.unique(np.round([pl.foot[:2] for pl in ground], 6), axis=0)
    assert len(feet) == res.trunks
    d, _ = cKDTree(feet).query(feet, 2)
    assert d[:, 1].min() >= 2 * S.foot_radius(p) + 0.25 - 1e-6
    spots = S.pillar_spots(feet.min(0) - 4, feet.max(0) + 4, p)
    ds, _ = cKDTree(spots).query(feet)
    assert ds.max() < 1e-6
    for pl in ground:                       # branches rise at least 45° to the column top
        if pl.path:
            a, b = pl.path[0], pl.path[1]
            assert a[2] - b[2] >= np.linalg.norm(a[:2] - b[:2]) * S.BRANCH_RISE - 1e-6
    a, r = S.hole_layout(p)
    top = S.raft_outline([pl for pl in ground], p)
    cs = S.hole_centres(top.bounds[:2], top.bounds[2:], a)
    from shapely import contains_xy
    inner = top.buffer(-(p.raft_height / np.tan(np.radians(p.raft_slot_angle))) - (r + 0.3))
    assert res.raft_holes == contains_xy(inner, cs[:, 0], cs[:, 1]).sum() > 10


def test_braces_are_thin_and_in_small_groups():
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    p = S.SupportParams()
    big = _lifted(trimesh.creation.box((30, 30, 2)))
    contacts = S.detect_contacts(big, p)
    planned = [pl for pl in S.plan_pillars(big, contacts, p)[0] if not pl.on_model]
    _, cols, _ = S.group_columns(big, planned, p)
    pairs = S._brace_pairs(cols, p.diamond_width, p.edge_width, p.brace_group)
    assert pairs
    n = len(cols)
    a, b = np.array(pairs).T
    _, lab = connected_components(coo_matrix((np.ones(len(a)), (a, b)), shape=(n, n)), directed=False)
    assert np.bincount(lab).max() <= p.brace_group
    assert min(p.edge_width, p.brace_ratio * p.pillar_bottom_width) < p.pillar_bottom_width * 0.6


def test_tight_gap_and_on_model_landing():
    # a shelf 0.6 mm above a lower step: tip (1 mm) cannot fit, a short link is used
    base = trimesh.creation.box((10, 10, 2))
    shelf = trimesh.creation.box((10, 10, 1), trimesh.transformations.translation_matrix((0, 0, 1.0 + 0.6 + 0.5)))
    post = trimesh.creation.box((2, 2, 3), trimesh.transformations.translation_matrix((-4, -4, 2.0)))
    m = _lifted(trimesh.boolean.union([base, shelf, post], engine="manifold"))
    _, res, islands = S.auto_support(m, S.SupportParams())
    assert islands == []
    assert any(pl.on_model and pl.tip_end[2] - pl.foot[2] < 1.0 for pl in res.pillars)


def test_plan_follows_part_transform():
    part = Part.from_mesh("t", _tee())
    part.position = np.array([3.0, -2.0, 7.0])
    part.rotation = rotation_matrix([0, 0, 1], 30)
    part.scale = np.array([1.0, 2.0, 1.0])
    cs = [S.Contact(np.array([1.0, 2.0, 3.0]), np.array([0.0, 0.6, -0.8]))]
    plan = S.SupportPlan.from_world(part, cs, S.SupportParams())
    back = plan.world_contacts(part)[0]
    assert np.allclose(back.point, cs[0].point) and np.allclose(back.normal, cs[0].normal)
    part.position = part.position + [5, 0, 0]
    assert np.allclose(plan.world_contacts(part)[0].point, cs[0].point + [5, 0, 0])


def test_unsupported_island_detection():
    a = trimesh.creation.box((4, 4, 4), trimesh.transformations.translation_matrix((0, 0, 2)))
    b = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((10, 0, 6)))
    isl = S.unsupported_islands([a, b])
    assert len(isl) == 1 and isl[0].z == pytest.approx(5.025, abs=0.06)
    assert abs(isl[0].point[0] - 10) < 2 and isl[0].area == pytest.approx(16, rel=0.1)


@pytest.mark.skipif(not (ROOT / "samples/arc-1a-attitude-4.stl").exists(), reason="reference sample missing")
def test_arc_reference_density():
    """arc.goo (SatelLite, EVO_30-60mm): 156 pillars on the raft, 0.7 mm pillars, 0.8 mm braces
    at 60°. GooSlicer's open algorithm should land in the same range on the same STL."""
    p = S.SupportParams()
    arc = trimesh.load(ROOT / "samples/arc-1a-attitude-4.stl")
    arc.apply_translation([-arc.bounds.mean(0)[0], -arc.bounds.mean(0)[1], p.lift - arc.bounds[0][2]])
    _, res, islands = S.auto_support(arc, p)
    assert islands == [] and res.mesh.is_watertight
    ground = sum(not pl.on_model for pl in res.pillars)
    assert 110 <= ground <= 200


def test_island_thresholds():
    """A speck that hangs ≤ 0.15 mm and stays under 5 mm² is ignored (raster artefact, 08 §5);
    a longer or larger one is reported with how far it hangs."""
    base = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((0, 0, 1)))
    def floater(sx, sy, sz):
        return trimesh.creation.box((sx, sy, sz), trimesh.transformations.translation_matrix((8, 0, 3 + sz / 2)))
    assert S.unsupported_islands([base, floater(0.5, 0.5, 0.1)]) == []
    isl = S.unsupported_islands([base, floater(0.5, 0.5, 0.5)])
    assert len(isl) == 1 and isl[0].height == pytest.approx(0.5, abs=0.06) and isl[0].area == pytest.approx(0.25, rel=0.3)
    isl = S.unsupported_islands([base, floater(3, 3, 0.1)])        # large: reported even when thin
    assert len(isl) == 1 and isl[0].area == pytest.approx(9, rel=0.15)


@pytest.mark.skipif(not (INSTALL / "resources/script/common").is_dir(), reason="needs GOOSLICER_SATELLITE_DIR")
def test_tree_params_from_real_templates():
    from gooslicer.support_defaults import load_templates
    ts = {t.name: t for t in load_templates(INSTALL / "resources/script/common")}
    assert S.SupportParams.from_template(ts["Tree_Medium"]) == S.SupportParams.tree_defaults()
    p = S.SupportParams.from_template(ts["Tree_Small"])
    assert p.style == "tree" and (p.critical_angle, p.anchor_dis, p.tip_top_width, p.tip_in_part) == (45, 2.5, 0.4, 0.1)
    assert (p.raft_offset, p.cross_start, p.cross_interval, p.cross_width) == (2, 3, 5, 0.3)


def _check_tree(model, p):
    contacts, res, islands = S.auto_support(model, p)
    assert islands == [] and res.mesh is not None and res.mesh.is_watertight
    pls, _, nodes, roots = S.plan_tree(model, contacts, p)
    slope = {1: 30.0, 2: p.max_branch_angle}.get(p.tree_height_type, 45.0)     # ° from horizontal
    run = 1 / math.tan(math.radians(slope))
    for nd in nodes:
        if nd.parent >= 0:
            a, b = nd.pos, nodes[nd.parent].pos
            drop = a[2] - b[2]
            assert drop >= -1e-9
            if p.tree_height_type == 1:                    # joints no higher than maxHeight
                assert b[2] <= p.base_z + p.max_branch_height + 1e-6
            else:
                assert np.linalg.norm(a[:2] - b[:2]) <= drop * run + 1e-6
    for pl in pls:
        if not pl.on_model:
            assert pl.path[-1][2] == pytest.approx(p.base_z) and np.allclose(pl.path[0], pl.tip_end)
    return contacts, res


def test_tree_tee_merges_branches():
    p = S.SupportParams.tree_defaults()
    assert S.SupportParams.from_dict(p.to_dict()) == p
    contacts, res = _check_tree(_lifted(_tee()), p)
    ground = sum(not pl.on_model for pl in res.pillars)
    assert ground >= 8 and 1 <= res.trunks < ground / 2
    # picking follows the branch path
    pl = next(pl for pl in res.pillars if pl.path and len(pl.path) > 2)
    mid = (pl.path[0] + pl.path[1]) / 2
    assert S.nearest_pillar(res.pillars, mid, 0.05) is not None


@pytest.mark.skipif(not (ROOT / "samples/arc-1a-attitude-4.stl").exists(), reason="reference sample missing")
def test_tree_arc_reference():
    p = S.SupportParams.tree_defaults()
    arc = trimesh.load(ROOT / "samples/arc-1a-attitude-4.stl")
    arc.apply_translation([-arc.bounds.mean(0)[0], -arc.bounds.mean(0)[1], p.lift - arc.bounds[0][2]])
    _, res = _check_tree(arc, p)
    ground = sum(not pl.on_model for pl in res.pillars)
    assert res.trunks < ground / 2 and res.braces > 0
    assert S.unsupported_islands([arc, res.mesh], 0.05) == []


def test_island_faces_mark_only_the_floating_underside():
    import trimesh
    from gooslicer import supports as S
    ground = trimesh.creation.box((10, 10, 2))
    ground.apply_translation((0, 0, 1))
    floating = trimesh.creation.box((4, 4, 2))
    floating.apply_translation((12, 3, 4))
    isl = S.unsupported_islands([ground, floating])
    assert len(isl) == 1 and isl[0].footprint is not None
    x0, y0, px, mask = isl[0].footprint
    assert abs(mask.sum() * px * px - 16) < 1.5                 # the 4 x 4 mm footprint
    sel_ground, sel_float = S.island_faces([ground, floating], isl)
    assert not sel_ground.any()
    assert sel_float.sum() == 2                                   # the two underside triangles
    assert np.allclose(floating.triangles_center[sel_float][:, 2], 3.0)
    # a hanging ball: its whole underside hangs, the top half does not count
    ball = trimesh.creation.icosphere(3, radius=5)
    ball.apply_translation((0, 0, 8))
    (sel,) = S.island_faces([ball], S.unsupported_islands([ball]))
    assert sel.any() and (ball.face_normals[sel][:, 2] < 0).all()


def test_island_faces_each_keeps_islands_apart():
    import trimesh
    from gooslicer import supports as S
    a = trimesh.creation.box((4, 4, 2))
    a.apply_translation((-10, 0, 4))
    b = trimesh.creation.box((4, 4, 2))
    b.apply_translation((10, 0, 6))
    isl = S.unsupported_islands([a, b])
    assert len(isl) == 2
    each = S.island_faces_each([a, b], isl)
    assert len(each) == 2
    for per_mesh in each:                          # each island marks one box's underside only
        assert sum(int(m.any()) for m in per_mesh) == 1
    combined = S.island_faces([a, b], isl)
    for k in range(2):
        assert (combined[k] == (each[0][k] | each[1][k])).all()


def test_joined_support_mesh_slices_like_the_union():
    import manifold3d as m3

    from gooslicer.slicer import _Body
    model = trimesh.creation.icosphere(3, radius=8)
    model.apply_translation([0, 0, 22])                   # tall enough for braces between columns
    p = S.SupportParams()
    res = S.build_supports(model, S.detect_contacts(model, p), p)
    assert res.mesh is not None and len(res.pillars) > 5 and res.braces > 0
    pieces = res.mesh.split(only_watertight=False)
    assert len(pieces) > len(res.pillars)                  # one closed shell per solid, not merged
    union = m3.Manifold.batch_boolean([m3.Manifold(m3.Mesh(vert_properties=np.asarray(x.vertices, np.float32),
                                                           tri_verts=np.asarray(x.faces, np.uint32)))
                                       for x in pieces], m3.OpType.Add)
    body = _Body(np.asarray(res.mesh.vertices), np.asarray(res.mesh.faces))
    assert body.mf is not None                             # the slicer takes it as a manifold
    for z in (0.3, 2.0, 5.0, 7.5):
        a = body.mf.slice(z).area()
        assert a > 0 and abs(a - union.slice(z).area()) < 1e-6 * max(a, 1)


def test_islands_see_a_model_that_is_not_closed():
    # a floating plate above a grounded post: one island, found even with a face missing
    post = trimesh.creation.box((2, 2, 4))
    post.apply_translation([0, 0, 2])
    plate = trimesh.creation.box((6, 6, 1))
    plate.apply_translation([10, 0, 3])
    open_plate = trimesh.Trimesh(plate.vertices, plate.faces[1:], process=False)
    assert not open_plate.is_watertight
    for top in (plate, open_plate):
        isl = S.unsupported_islands([post, top], layer_height=0.1)
        assert len(isl) == 1 and abs(isl[0].point[0] - 10) < 3.5


@pytest.mark.parametrize("tilt, cap, expect", [(0, 30, 0), (20, 30, 20), (60, 30, 30), (60, 45, 45), (85, 30, 30)])
def test_tip_follows_the_normal_up_to_the_cap(tilt, cap, expect):
    """SatelLite's rule (10 §5): the tip leaves along the outward normal, tilted no further than
    max_tip_angle from vertical, keeping the normal's heading."""
    model = _lifted(trimesh.creation.box((40, 40, 10)), 20)
    a = math.radians(tilt)
    n = np.array([math.sin(a), 0.0, -math.cos(a)])            # heading +X
    c = S.Contact(np.array([0.0, 0.0, 20.0]), n, S.OVERHANG)
    p = S.SupportParams(max_tip_angle=cap, raft=False)
    pillars, rejected = S.plan_pillars(model, [c], p)
    assert not rejected
    d = pillars[0].tip_end - c.point
    d /= np.linalg.norm(d)
    assert math.degrees(math.acos(-d[2])) == pytest.approx(expect, abs=1e-6)
    if expect:
        assert d[0] > 0 and abs(d[1]) < 1e-9


def test_default_cap_is_satellites():
    assert S.SupportParams().max_tip_angle == 30.0


@pytest.mark.parametrize("height_type", [1, 2])
def test_tree_height_types(height_type):
    """SatelLite's trunk.heightType (EleTriBuilder FUN_18001e680, 08 §8): 1 caps joints at
    maxHeight above the raft, 2 sets the branch slope from maxBranchAngle."""
    from dataclasses import replace
    p = replace(S.SupportParams.tree_defaults(), tree_height_type=height_type, max_branch_height=3.0,
                max_branch_angle=60.0)
    _check_tree(_lifted(_tee()), p)


def test_tree_default_has_no_height_limit():
    p = S.SupportParams.tree_defaults()
    assert p.tree_height_type == 0
    plate = _lifted(trimesh.creation.box((30, 4, 1)), 20)
    _, _, nodes, _ = S.plan_tree(plate, S.detect_contacts(plate, p), p)
    drops = [nd.pos[2] - nodes[nd.parent].pos[2] for nd in nodes if nd.parent >= 0]
    assert drops and max(drops) > p.max_branch_height       # the old 5 mm drop limit is gone


def test_contacts_keep_back_from_overhang_edges():
    """08 §2: no overhang contact nearer the region's edge than borderOffset, or a quarter of
    the region's depth on narrow strips, which still get supported."""
    p = S.SupportParams()
    plate = _lifted(trimesh.creation.box((10, 10, 1)), 10)
    cs = [c for c in S.detect_contacts(plate, p) if c.kind == S.OVERHANG]
    assert cs
    xy = np.array([c.point[:2] for c in cs])
    assert (5 - np.abs(xy).max(axis=1) >= p.border_offset - 1e-6).all()
    strip = _lifted(trimesh.creation.box((10, 0.8, 1)), 10)      # 0.4 mm deep: inset 0.1 mm
    cs = [c for c in S.detect_contacts(strip, p) if c.kind == S.OVERHANG]
    assert len(cs) >= 3 and all(0.4 - abs(c.point[1]) >= 0.1 - 1e-6 for c in cs)


def _section_area(solids, z):
    import manifold3d as m3
    return m3.Manifold.batch_boolean(solids, m3.OpType.Add).slice(z).area()


def test_tip_shapes():
    """08 §11: the contact mark of each tip shape, and the shape at the support end."""
    a, b, ra, rb = [0, 0, 0], [0, 0, 1], 0.3, 0.16
    near_contact, near_support = 0.999, 0.001
    marks = {sh: _section_area(S.tip_piece(a, b, ra, rb, sh, 64), near_contact) for sh in S.TIP_SHAPES}
    assert marks["cone"] == pytest.approx(math.pi * rb ** 2, rel=0.02)
    assert marks["cylinder"] == pytest.approx(marks["cone"], rel=0.01)
    assert marks["cube"] == pytest.approx((2 * rb) ** 2, rel=0.02)
    t = 2 * rb / 3
    assert marks["cross"] == pytest.approx(2 * (2 * rb) * t - t * t, rel=0.03)
    # a cylinder stays at the contact diameter; the others widen to the support end
    assert _section_area(S.tip_piece(a, b, ra, rb, "cylinder", 64), near_support) == pytest.approx(marks["cone"], rel=0.02)
    assert _section_area(S.tip_piece(a, b, ra, rb, "cube", 64), near_support) == pytest.approx((2 * ra) ** 2, rel=0.02)
    # cube sides square to the lean: a tip leaning along +X has a side along Y
    lean = S.tip_piece([0, 0, 0], [1, 0, 1], ra, rb, "cube", 16)[0].to_mesh()
    v = np.asarray(lean.vert_properties)[:, :3]
    assert np.ptp(v[:, 1]) == pytest.approx(2 * ra, abs=1e-6)


def test_tip_shape_and_base_tip_in_supports():
    """Shapes and break points reach the built supports, and survive the plan's dict form."""
    from dataclasses import replace
    m = _lifted(trimesh.creation.box((10, 10, 2)))
    c = [S.Contact(np.array([0.0, 0, m.bounds[0][2]]), np.array([0, 0, -1.0]), S.MANUAL)]
    vols = {}
    for sh in S.TIP_SHAPES:
        p = replace(S.SupportParams(), tip_shape=sh, tip_ball=False)
        r = S.build_supports(m, c, p)
        assert len(r.pillars) == 1 and r.mesh is not None
        vols[sh] = r.mesh.volume
    assert len({round(v, 4) for v in vols.values()}) == 4
    p = replace(S.SupportParams(), tip_shape="cross", bot_tip_shape="cube", bot_ball=True, bot_ball_diameter=0.6)
    assert S.SupportParams.from_dict(p.to_dict()) == p
    # a support landing on the model gets the base tip shape and its break point
    shelf = trimesh.util.concatenate([trimesh.creation.box((10, 10, 1)),
                                      trimesh.creation.box((10, 10, 1)).apply_translation([0, 0, 8])])
    sc = [S.Contact(np.array([0.0, 0, 7.5]), np.array([0, 0, -1.0]), S.MANUAL)]
    q = replace(S.SupportParams(), raft=False)
    r0 = S.build_supports(shelf, sc, q)
    r1 = S.build_supports(shelf, sc, replace(q, bot_tip_shape="cube", bot_ball=True, bot_ball_diameter=0.8))
    assert r0.pillars[0].on_model and r1.pillars[0].on_model
    assert r1.mesh.volume > r0.mesh.volume


def _bumpy():
    a = trimesh.creation.icosphere(4, radius=8)
    t = trimesh.creation.torus(6, 1.5)
    t.apply_translation([0, 0, 9])
    return _lifted(trimesh.util.concatenate([a, t]))


def test_segment_check_shortcuts_change_no_answer(monkeypatch):
    """The distance grid only decides what it can prove (08 §8 Speed): with its shortcuts off,
    every segment gets the same answer from the exact tests alone."""
    from gooslicer.raycast import Caster
    m = _bumpy()
    rng = np.random.default_rng(11)
    A = rng.uniform(m.bounds[0] - 2, m.bounds[1] + 2, (600, 3))
    B = A + rng.normal(0, 4, (600, 3))
    A[:100] = m.vertices[rng.integers(0, len(m.vertices), 100)]    # tip ends on the surface
    C = rng.choice([0.1, 0.4, 0.9], len(A))
    fast = S._segments_clear(m, A, B, C)
    monkeypatch.setattr(Caster, "far_outside", lambda self, P, need: np.zeros(len(np.atleast_2d(P)), bool))
    monkeypatch.setattr(Caster, "maybe_inside", lambda self, P: np.zeros(len(np.atleast_2d(P)), bool))
    monkeypatch.setattr(Caster, "surely_near", lambda self, P, need: np.zeros(len(np.atleast_2d(P)), bool))
    exact = S._segments_clear(m, A, B, C)
    assert (fast == exact).all()
    assert fast.any() and (~fast).any()


_GPU_ISLANDS = """
import json, trimesh
from gooslicer import supports as S
from gooslicer.gl_headless import egl_context, HeadlessUnavailable
try:
    with egl_context():
        pass
except HeadlessUnavailable as e:
    print(json.dumps({"skip": str(e)})); raise SystemExit
base = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((0, 0, 1)))
meshes = [base] + [trimesh.creation.box((s, s, s), trimesh.transformations.translation_matrix((8 * i, 6, 3 + s)))
                   for i, s in enumerate((0.5, 1.0, 2.0, 3.0))]
out = {}
for gpu in (False, True):
    out[str(gpu)] = [[i.z, i.area, i.height, list(i.point)] for i in S.unsupported_islands(meshes, 0.05, gpu=gpu)]
print(json.dumps(out))
"""


def test_gpu_island_check_matches_cpu():
    """The island check drawn on the GPU in a headless EGL context (08 §5) finds the same
    islands as the CPU. In its own process, as in the app's workers."""
    import json
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-c", _GPU_ISLANDS], capture_output=True, text=True, timeout=300,
                       cwd=ROOT)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    if "skip" in out:
        pytest.skip("no headless OpenGL: " + out["skip"])
    cpu, gpu = out["False"], out["True"]
    assert len(cpu) == 4 and len(gpu) == len(cpu)
    for c, g in zip(cpu, gpu):
        assert g[0] == pytest.approx(c[0]) and g[2] == pytest.approx(c[2])
        assert g[1] == pytest.approx(c[1], rel=0.05)
        assert np.allclose(g[3], c[3], atol=0.2)


def test_gpu_island_check_falls_back_to_the_cpu(monkeypatch):
    from gooslicer import gl_headless

    def broken():
        raise gl_headless.HeadlessUnavailable("no GPU here")
    monkeypatch.setattr(gl_headless, "egl_context", broken)
    a = trimesh.creation.box((4, 4, 4), trimesh.transformations.translation_matrix((0, 0, 2)))
    b = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((10, 0, 6)))
    cpu = S.unsupported_islands([a, b])
    gpu = S.unsupported_islands([a, b], gpu=True)
    assert [(i.z, i.area, i.height) for i in gpu] == [(i.z, i.area, i.height) for i in cpu] and len(cpu) == 1


def test_no_inner_support_routes_round_the_model():
    # a slab high over a small block: with inner support off, tips above the block reach the raft
    # through a branch round it instead of landing on it or being dropped
    block = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((0, 0, 1)))
    slab = trimesh.creation.box((16, 6, 2), trimesh.transformations.translation_matrix((0, 0, 9)))
    m = _lifted(trimesh.util.concatenate([block, slab]))
    p = S.SupportParams(inner_support=False)
    contacts = S.detect_contacts(m, p)
    planned, _ = S.plan_pillars(m, contacts, p)
    routed = [pl for pl in planned if pl.route]
    assert routed and not any(pl.on_model for pl in planned)
    res = S.build_supports(m, contacts, p)
    assert not any(pl.on_model for pl in res.pillars)
    over = [pl for pl in res.pillars if pl.tip_end[2] > 10 and np.abs(pl.tip_end[:2]).max() < 1.5]
    assert over and all(pl.path and np.abs(pl.path[1][:2]).max() > 2 for pl in over)
    assert len(res.rejected) < len(routed)


@pytest.mark.parametrize("tree", [False, True])
def test_raft_only_supports_touch_the_model_only_at_their_tips(tree):
    # a slab over a block beside a wall: drops, branches and columns all keep off the model
    block = trimesh.creation.box((4, 4, 2), trimesh.transformations.translation_matrix((0, 0, 1)))
    slab = trimesh.creation.box((16, 6, 2), trimesh.transformations.translation_matrix((0, 0, 9)))
    wall = trimesh.creation.box((1, 6, 8), trimesh.transformations.translation_matrix((9, 0, 5)))
    m = _lifted(trimesh.util.concatenate([block, slab, wall]))
    p = S.SupportParams.tree_defaults() if tree else S.SupportParams()
    p = replace(p, inner_support=False)
    contacts, res, _ = S.auto_support(m, p)
    assert res.pillars and not any(pl.on_model for pl in res.pillars)
    pts = trimesh.sample.sample_surface_even(res.mesh, 20000, seed=1)[0]
    near = pts[trimesh.proximity.signed_distance(m, pts) > -0.05]
    tips = np.array([c.point for c in contacts])
    gap = np.linalg.norm(near[:, None] - tips[None], axis=2).min(1) if len(near) else np.zeros(0)
    assert (gap < p.tip_length + 0.6).all()
