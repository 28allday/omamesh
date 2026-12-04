"""Models from drawings: a sheet with several views of one thing (side, top, front), or the views as
separate pictures, in place of a photograph.

Two pieces:

`split_sheet` finds the views on a sheet and cuts each one out. It works on line drawings and on shaded
concept art, light on dark or dark on light, with a grid, frames, labels and dimension lines around the views.

`together` lets the model follow several views at once. TRELLIS.2 takes one picture; here, at every sampling
step, it is asked about each view and the answers are combined. The model is not told where each view was
taken from: it works that out for each picture, as it does for a single one.
"""
import contextlib

import numpy as np

VIEW_NAMES = ("side", "top", "front")
COMBINE = ("turns", "average")


def _disk(r):
    y, x = np.ogrid[-r:r + 1, -r:r + 1]
    return x * x + y * y <= r * r + 0.5


def _stand_out(rgb):
    """How far each pixel stands out from the sheet's own colour, and the sheet's noise. The sheet's colour is
    its commonest shade, allowed to drift slowly across the page (a vignette): one smooth surface fitted to
    the whole page, since a single view may cover a third of it."""
    lum = rgb.astype(np.float32).max(2)
    if np.median(lum) > 128:                                      # dark on light
        lum = 255.0 - rgb.astype(np.float32).min(2)
    s = 8
    small = lum[::s, ::s]
    h, w = small.shape
    yy, xx = np.mgrid[0:h, 0:w]
    x, y = xx.ravel() / w - 0.5, yy.ravel() / h - 0.5
    A = np.stack((np.ones_like(x), x, y, x * x, y * y, x * y), 1)
    v = small.ravel()
    fit = np.full(len(v), float(np.argmax(np.bincount(v.astype(np.int32), minlength=256))), np.float32)
    for band in (16.0, 10.0, 7.0):
        ok = np.abs(v - fit) < band
        coef = np.linalg.lstsq(A[ok], v[ok], rcond=None)[0]
        fit = (A @ coef).astype(np.float32)
    H, W = lum.shape
    Y, X = np.mgrid[0:H, 0:W]
    X, Y = X / s / w - 0.5, Y / s / h - 0.5
    back = coef[0] + coef[1] * X + coef[2] * Y + coef[3] * X * X + coef[4] * Y * Y + coef[5] * X * Y
    resid = np.abs(v - fit)
    return lum - back, float(np.median(resid[resid < 7.0])) + 1.0


def view_boxes(rgb, most=3, margin=0.04):
    """Where the views are on a sheet: the places thick with drawing. A grid is thin on the ground and
    lettering is small, so neither counts. Boxes (x0, y0, x1, y1), largest first."""
    from scipy import ndimage as ndi

    H, W = rgb.shape[:2]
    diff, noise = _stand_out(rgb)
    win = max(15, W // 60) | 1
    dense = ndi.uniform_filter((diff > max(8.0, 3.0 * noise)).astype(np.float32), win) > 0.45
    dense = ndi.binary_opening(dense, _disk(max(4, W // 250)))
    lab, n = ndi.label(dense)
    if not n:
        return []
    sizes = ndi.sum(dense, lab, range(1, n + 1))
    boxes = []
    for i in np.argsort(sizes)[::-1][:most]:
        if sizes[i] < 0.004 * H * W or sizes[i] < 0.08 * sizes.max():
            break
        sl = ndi.find_objects((lab == i + 1).astype(np.int32))[0]
        y0, y1, x0, x1 = sl[0].start, sl[0].stop, sl[1].start, sl[1].stop
        pad = int(margin * max(x1 - x0, y1 - y0)) + win
        boxes.append((max(x0 - pad, 0), max(y0 - pad, 0), min(x1 + pad, W), min(y1 + pad, H)))
    return boxes


def split_sheet(image, cut):
    """The views drawn on a sheet, each cut out: [(name, RGBA image)], side view first.

    `cut(rgb_image) -> RGBA image` removes a picture's background (the engine's own remover). A sheet with
    fewer than two views gives an empty list: it is an ordinary picture.

    Which is which: the side view is the one that is not mirror-symmetric; of the others, the top view is
    the one as long as the side view. With two views they are simply the less and the more symmetric."""
    from PIL import Image
    from scipy import ndimage as ndi

    rgb = np.array(image.convert("RGB"))
    found = []
    for bx in view_boxes(rgb):
        rgba = np.array(cut(Image.fromarray(rgb[bx[1]:bx[3], bx[0]:bx[2]])).convert("RGBA")
                        .resize((bx[2] - bx[0], bx[3] - bx[1])))
        m = ndi.binary_opening(ndi.binary_fill_holes(rgba[..., 3] > 127), _disk(2))
        lab, n = ndi.label(m)
        if not n:
            continue
        if n > 1:
            m = lab == 1 + int(np.argmax(ndi.sum(m, lab, range(1, n + 1))))
        rows, cols = np.flatnonzero(m.any(1)), np.flatnonzero(m.any(0))
        m = m[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
        colour = rgb[bx[1]:bx[3], bx[0]:bx[2]][rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
        upright = (m & m[:, ::-1]).sum() / max((m | m[:, ::-1]).sum(), 1)
        level = (m & m[::-1]).sum() / max((m | m[::-1]).sum(), 1)
        found.append({"picture": Image.fromarray(np.dstack((colour, (m * 255).astype(np.uint8)))),
                      "sym": max(upright, level), "w": m.shape[1], "h": m.shape[0],
                      "along": m.shape[0] if upright >= level else m.shape[1]})
    if len(found) < 2:
        return []
    side = min(found, key=lambda v: v["sym"])
    rest = [v for v in found if v is not side]
    side_len = max(side["w"], side["h"])
    rest.sort(key=lambda v: abs(np.log(v["along"] / side_len)))    # the top view is as long as the side view
    return [(name, v["picture"]) for name, v in zip(VIEW_NAMES, [side] + rest)]


def _view_masks(alpha, size=64):
    """A view's outline, stretched to a square, every way round it can lie (4 turns, each mirrored or not)."""
    from PIL import Image

    im = Image.fromarray(((np.asarray(alpha) > 127) * 255).astype(np.uint8))
    out = []
    for k in range(4):
        for mirror in (False, True):
            t = im.rotate(90 * k, expand=True)
            if mirror:
                t = t.transpose(Image.FLIP_LEFT_RIGHT)
            out.append(np.asarray(t.resize((size, size), Image.BILINEAR)) > 127)
    return out


def frame_fit(points, alphas, size=64):
    """Which way round a shape (points, N x 3) sits, judged against its drawing: (how well it then matches the
    three views together, 0..3; its axes as rows: length, up, across).

    The shape's own axes are not known. A model can come out turned any amount about its upright, and its
    longest direction is not always its length (an aircraft can be as wide as it is long). So each likely
    upright is tried (the three axes it was made on, and the three it is spread along), and about each the
    shape is turned through half a circle in small steps; the views themselves decide."""
    from scipy import ndimage as ndi

    points = np.asarray(points, np.float64)
    if len(points) > 40000:
        points = points[:: len(points) // 40000 + 1]
    middle = points.mean(0)
    centred = points - middle
    _, vec = np.linalg.eigh(np.cov(centred.T))
    pictures = {k: np.array(_view_masks(alphas[k], size)) for k in VIEW_NAMES}
    planes = {"side": (0, 1), "top": (0, 2), "front": (2, 1)}      # (across the picture, up the picture)

    def score_of(frame):
        q = centred @ frame.T
        lo, hi = q.min(0), q.max(0)
        q = np.clip(((q - lo) / np.maximum(hi - lo, 1e-9) * size).astype(int), 0, size - 1)
        total = 0.0
        for key, (a_, b_) in planes.items():
            mask = np.zeros((size, size), bool)
            mask[size - 1 - q[:, b_], q[:, a_]] = True
            mask = ndi.binary_fill_holes(ndi.binary_dilation(mask))
            both = (pictures[key] & mask).sum((1, 2))
            either = (pictures[key] | mask).sum((1, 2))
            total += float((both / np.maximum(either, 1)).max())
        return total

    def frame_at(upright, beside, angle):
        along = np.cos(angle) * beside + np.sin(angle) * np.cross(upright, beside)
        return np.array([along, upright, np.cross(along, upright)])

    best = (-1.0, np.eye(3))
    for upright in (*np.eye(3), *vec.T):
        beside = np.cross(upright, [1.0, 0.0, 0.0])
        if np.linalg.norm(beside) < 0.3:
            beside = np.cross(upright, [0.0, 1.0, 0.0])
        beside /= np.linalg.norm(beside)
        scores = [(score_of(frame_at(upright, beside, t)), t) for t in np.radians(np.arange(0, 180, 6))]
        top, t0 = max(scores)
        for t in t0 + np.radians([-4, -2, 2, 4]):                  # a closer look either side of the best
            top, t0 = max((top, t0), (score_of(frame_at(upright, beside, t)), t))
        if top > best[0]:
            best = (top, frame_at(upright, beside, t0))
    return best


@contextlib.contextmanager
def together(pipeline, views, combine="turns", alphas=None, report=None, choose=False, only=None):
    """While open, the pipeline follows all of `views` (prepared pictures), whatever picture it is handed.

    turns:   one view per sampling step, in turn. Every view steers the result and none can fight another
             within a step.
    average: every view at every step, the model's answers averaged. Fuses the views more closely, and can
             fall apart when two views disagree about what they show (for one: drawn at different scales).

    With `alphas` (the outline of each view: {"side": .., "top": .., "front": ..}, views in that order) the
    drawing is also the judge. No one way of following the views is right for every drawing: all together can
    mangle a shape that any single view gets right, and a single view invents what it cannot see. The rough
    shape is cheap to make, so it is made each way (the views together, and each view alone), each is matched
    against the three outlines, and the best is the one the model is finished from. `report(text)` is told
    which won."""
    import torch
    from trellis2.pipelines.samplers.flow_euler import FlowEulerSampler

    if combine not in COMBINE:
        raise ValueError(f"combine must be one of {COMBINE}")
    one_cond, one_step = pipeline.get_cond, FlowEulerSampler._inference_model
    rough = pipeline.sample_sparse_structure
    # `only`: follow just these views (by position) while open, e.g. [0] for the first alone
    state = {"i": 0, "use": list(only) if only else list(range(len(views)))}

    def all_cond(image, resolution, include_neg_cond=True):
        c = one_cond(views, resolution, include_neg_cond)
        if "neg_cond" in c:
            c["neg_cond"] = c["neg_cond"][:1]                     # (no picture: the same whichever view)
        return c

    def many_step(self, model, x_t, t, cond=None, **kwargs):
        if cond is None or cond.shape[0] <= x_t.shape[0]:
            return one_step(self, model, x_t, t, cond, **kwargs)
        use = state["use"]
        if combine == "turns" or len(use) == 1:
            i = use[state["i"] % len(use)]
            state["i"] += 1
            return one_step(self, model, x_t, t, cond[i:i + 1], **kwargs)
        total = None
        for i in use:
            pred = one_step(self, model, x_t, t, cond[i:i + 1], **kwargs)
            total = pred if total is None else total + pred
        return total / len(use)

    def best_rough(*args, **kwargs):
        ways = [("the views together", list(range(len(views))))]
        ways += [(f"the {name} view", [i]) for i, name in enumerate(VIEW_NAMES[:len(views)])]
        cpu, gpu = torch.get_rng_state(), torch.cuda.get_rng_state()
        best = None
        for label, use in ways:
            torch.set_rng_state(cpu)
            torch.cuda.set_rng_state(gpu)                         # (the same start for each, so only the way differs)
            state["use"], state["i"] = use, 0
            coords = rough(*args, **kwargs)
            score = frame_fit(coords[:, 1:4].float().cpu().numpy(), alphas)[0] if len(coords) else -1.0
            if report:
                report(f"rough shape from {label}: matches the drawing {score / 3:.0%}")
            if best is None or score > best[0]:
                best = (score, label, use, coords)
        score, label, use, coords = best
        state["use"], state["i"] = use, 0
        if report:
            report(f"shape taken from {label}")
        return coords

    pipeline.get_cond = all_cond
    FlowEulerSampler._inference_model = many_step
    # NOT USED YET: judged on the rough shape (a 32-cell grid) the ways come out too close to call, and on the
    # F-4 sheet it picked the wrong one. Kept for when the judge is better; `choose` turns it on.
    if choose and alphas and len(views) == len(VIEW_NAMES) and all(k in alphas for k in VIEW_NAMES):
        pipeline.sample_sparse_structure = best_rough
    try:
        yield
    finally:
        del pipeline.get_cond                                      # back to the class's own methods
        pipeline.__dict__.pop("sample_sparse_structure", None)
        FlowEulerSampler._inference_model = one_step


def _outline(ctx, v, f, a, b, size):
    """The model seen square-on: a mask of its outline in the plane of coordinates a (across) and b (up),
    each scaled to fill the picture."""
    lo, hi = v.min(0), v.max(0)
    x = (v[:, a] - lo[a]) / (hi[a] - lo[a]) * 2 - 1
    y = (v[:, b] - lo[b]) / (hi[b] - lo[b]) * 2 - 1
    c = 3 - a - b
    z = (v[:, c] - lo[c]) / (hi[c] - lo[c]) * 1.8 - 0.9
    torch, Image, dr = _repaint_tools
    pos = torch.tensor(np.stack((x, y, z, np.ones_like(x)), 1)[None], dtype=torch.float32, device="cuda")
    rast, _ = dr.rasterize(ctx, pos, torch.tensor(f, dtype=torch.int32, device="cuda"), size)
    return (rast[0, ..., 3] > 0).cpu().numpy()[::-1]               # row 0 = top


def _nearest(ctx, v, f, a, b, toward, size):
    """What a viewer sees first, looking square-on from the +c side (toward = 1) or the -c side (-1), c being
    the third axis: for each pixel of the picture (a across, b up) the c of the nearest surface, 0..1; where
    there is nothing, a value no surface can be behind."""
    torch, Image, dr = _repaint_tools
    lo, hi = v.min(0), v.max(0)
    c = 3 - a - b
    x = (v[:, a] - lo[a]) / (hi[a] - lo[a]) * 2 - 1
    y = (v[:, b] - lo[b]) / (hi[b] - lo[b]) * 2 - 1
    z = -toward * ((v[:, c] - lo[c]) / (hi[c] - lo[c]) * 1.8 - 0.9)      # (the smallest z is kept)
    pos = torch.tensor(np.stack((x, y, z, np.ones_like(x)), 1)[None], dtype=torch.float32, device="cuda")
    rast, _ = dr.rasterize(ctx, pos, torch.tensor(f, dtype=torch.int32, device="cuda"), size)
    hit = (rast[0, ..., 3] > 0).cpu().numpy()[::-1]
    depth = (-toward * rast[0, ..., 2].cpu().numpy()[::-1] + 0.9) / 1.8
    return np.where(hit, depth, -np.inf if toward > 0 else np.inf)


def _in_sight(depth, toward, qa, qb, qc, slack=0.012):
    """Which points (qa across, qb up, qc deep, each 0..1) are the first thing seen at their place in the
    picture, give or take `slack` and a pixel either way (edges are never exact)."""
    from scipy import ndimage as ndi

    h, w = depth.shape
    far = ndi.minimum_filter(depth, 3) if toward > 0 else ndi.maximum_filter(depth, 3)
    col = np.clip((qa * w).astype(int), 0, w - 1)
    row = np.clip(((1 - qb) * h).astype(int), 0, h - 1)
    return toward * (qc - far[row, col]) > -slack


def _best_fit(mask, picture):
    """How to lay a view over the model's outline: (turns of 90 degrees, mirrored?, how well it then fits)."""
    torch, Image, dr = _repaint_tools
    best = None
    for k in range(4):
        for mirror in (False, True):
            im = picture.rotate(90 * k, expand=True)
            if mirror:
                im = im.transpose(Image.FLIP_LEFT_RIGHT)
            a = np.array(im.resize((mask.shape[1], mask.shape[0]), Image.BILINEAR))[..., 3] > 127
            fit = (a & mask).sum() / max((a | mask).sum(), 1)
            if best is None or fit > best[2] + 1e-4:
                best = (k, mirror, float(fit), im)
    return best


def _sample(im, u, v):
    """Colour and cover of a picture at (u across 0..1, v up 0..1), by the nearest four pixels."""
    a = np.asarray(im.convert("RGBA"), np.float32)
    h, w = a.shape[:2]
    x = np.clip(u * w - 0.5, 0, w - 1.001)
    y = np.clip((1 - v) * h - 0.5, 0, h - 1.001)
    x0, y0 = x.astype(int), y.astype(int)
    fx, fy = (x - x0)[:, None], (y - y0)[:, None]
    c = (a[y0, x0] * (1 - fx) * (1 - fy) + a[y0, x0 + 1] * fx * (1 - fy)
         + a[y0 + 1, x0] * (1 - fx) * fy + a[y0 + 1, x0 + 1] * fx * fy)
    return c[:, :3], c[:, 3] / 255.0


def repaint(glb_path, pictures, least_fit=0.45):
    """Paint a finished model with its own drawing: the colours of the side, top and front views laid onto it.

    The model-making step invents a texture; a drawing already shows what the thing looks like from three
    sides. Each point of the surface takes its colour from the view that faces it (side view for the flanks
    and the underside, top view for what faces up, front view for what faces forward), blended where the
    surface turns; what no view covers keeps the texture it had. Each view is fitted to the model's own
    outline from that side (stretched to its box, turned or mirrored whichever way matches best), so it does
    not matter which way a view was drawn. Returns how well each view fitted, or None if nothing was changed
    (a view missing, or the model's outline too unlike the drawing's)."""
    import torch
    import trimesh
    from PIL import Image
    from scipy import ndimage as ndi
    import nvdiffrast.torch as dr

    global _repaint_tools
    _repaint_tools = (torch, Image, dr)
    scene = trimesh.load(glb_path)
    mesh = scene.dump(concatenate=True) if isinstance(scene, trimesh.Scene) else scene
    v, f = np.asarray(mesh.vertices, np.float64), np.asarray(mesh.faces)
    uv = np.asarray(mesh.visual.uv, np.float64)
    n = np.asarray(mesh.vertex_normals, np.float64)
    old = mesh.visual.material.baseColorTexture.convert("RGB")
    T = old.size[0]
    ctx = dr.RasterizeCudaContext()

    # The model's own axes. It is not always made standing square: it can come out turned or tilted, and then
    # no view lines up with it. Which way round it sits is decided by the views themselves (frame_fit).
    # The model is then SET SQUARE (length along X, up along Y), so it also stands upright when it is opened.
    S = 1024
    pictures = {k: im.convert("RGBA") for k, im in pictures.items()}
    if not all(k in pictures for k in VIEW_NAMES):
        return None
    length, up, width = 0, 1, 2
    middle = v.mean(0)
    _, frame = frame_fit(v, {k: np.asarray(pictures[k])[..., 3] for k in VIEW_NAMES})

    def fitted(frame):
        vv = (v - middle) @ frame.T
        return {
            "side": _best_fit(_outline(ctx, vv, f, length, up, (S // 4, S)), pictures["side"]),
            "top": _best_fit(_outline(ctx, vv, f, length, width, (S // 4, S)), pictures["top"]),
            "front": _best_fit(_outline(ctx, vv, f, width, up, (S // 2, S // 2)), pictures["front"]),
        }

    fits = fitted(frame)
    if fits["side"][0] == 2:                                      # the side view only fits upside down: it IS upside down
        frame = np.array([frame[0], -frame[1], -frame[2]])
        fits = fitted(frame)
    turn = np.eye(4)
    turn[:3, :3] = frame
    turn[:3, 3] = -frame @ middle
    mesh.apply_transform(turn)
    v, n = np.asarray(mesh.vertices, np.float64), np.asarray(mesh.vertex_normals, np.float64)
    if min(fit[2] for fit in fits.values()) < least_fit:
        return None                                               # the model is not the drawing's shape: leave it

    # every texel of the texture: where on the surface it is, and which way that faces
    clip = np.stack((uv[:, 0] * 2 - 1, 1 - 2 * uv[:, 1], np.zeros(len(uv)), np.ones(len(uv))), 1)
    tri = torch.tensor(f, dtype=torch.int32, device="cuda")
    rast, _ = dr.rasterize(ctx, torch.tensor(clip[None], dtype=torch.float32, device="cuda"), tri, (T, T))
    attr = torch.tensor(np.concatenate((v, n), 1)[None], dtype=torch.float32, device="cuda")
    got, _ = dr.interpolate(attr, rast, tri)
    covered = (rast[0, ..., 3] > 0).cpu().numpy()
    got = got[0].cpu().numpy()[covered]
    p, nn = got[:, :3], got[:, 3:]
    nn /= np.maximum(np.linalg.norm(nn, axis=1, keepdims=True), 1e-9)
    lo, hi = v.min(0), v.max(0)
    q = (p - lo) / (hi - lo)                                       # 0..1 along each of the model's axes

    # What each view can actually see. Without this a part in front paints the part behind it: a fin's picture
    # lands on the hull beside it, and a tower's on the deck under its overhang.
    long_, tall = (512, 2048), (1024, 1024)
    seen_side = np.where(nn[:, width] >= 0,
                         _in_sight(_nearest(ctx, v, f, length, up, 1, long_), 1, q[:, length], q[:, up], q[:, width]),
                         _in_sight(_nearest(ctx, v, f, length, up, -1, long_), -1, q[:, length], q[:, up], q[:, width]))
    seen_top = _in_sight(_nearest(ctx, v, f, length, width, 1, long_), 1, q[:, length], q[:, width], q[:, up])
    seen_end = [_in_sight(_nearest(ctx, v, f, width, up, t, tall), t, q[:, width], q[:, up], q[:, length])
                for t in (1, -1)]

    colour = np.zeros((len(p), 3))
    weight = np.zeros(len(p))
    plan = {  # view: (across, up-the-picture, how strongly this view sees a point facing nn)
        # (fourth powers: a narrow band where two views meet. The views never line up exactly, and a wide
        # blend shows both at once, as a ghost.)
        "side": (q[:, length], q[:, up], (nn[:, width] ** 4 + np.minimum(nn[:, up], 0) ** 4 * 0.6) * seen_side),
        "top": (q[:, length], q[:, width], np.maximum(nn[:, up], 0) ** 4 * seen_top),
        "front": (q[:, width], q[:, up], None),
    }
    # the front view faces the model's nose: the end of the length axis its side view's nose is at
    for key in ("side", "top", "front"):
        a, b, w = plan[key]
        im = fits[key][3]
        if key == "front":
            # try both ends; the nose is the end whose facing points are better covered by the front picture
            _, cover = _sample(im, a, b)
            ends = [(np.maximum(t * nn[:, length], 0) ** 4) * seen_end[i] for i, t in enumerate((1, -1))]
            nose = 0 if (ends[0] * cover).sum() / max(ends[0].sum(), 1e-9) >= \
                (ends[1] * cover).sum() / max(ends[1].sum(), 1e-9) else 1
            w = ends[nose]
        c, cover = _sample(im, a, b)
        w = w * (cover > 0.5)
        colour += c * w[:, None]
        weight += w
    # A point no view sees (hidden behind another part, or facing away from all three) takes its paint from
    # the seen points NEAREST TO IT ON THE MODEL that face much the same way: the side of a tower behind a fin
    # is painted like the tower's side around it, not like the fin. Several neighbours are averaged, nearer
    # ones counting for more, so the borrowed paint has no hard patches or streaks. (Nearest in the texture
    # itself was tried first: neighbours in the atlas can be far apart on the model, and it smeared.)
    from scipy.spatial import cKDTree

    painted = weight > 0.02
    paint = np.zeros((len(p), 3))
    paint[painted] = colour[painted] / weight[painted, None]
    if painted.any() and not painted.all():
        src = np.flatnonzero(painted)[::3]                         # (a third of them is plenty to borrow from)
        tree = cKDTree(p[src])
        want = np.flatnonzero(~painted)
        dist, near = tree.query(p[want], k=8, workers=-1)
        alike = np.einsum("ik,ijk->ij", nn[want], nn[src][near])   # how far each neighbour faces the same way
        w8 = np.maximum(alike, 0.05) ** 2 / (dist + 1e-4 * (hi - lo).max()) ** 2
        paint[want] = (paint[src][near] * w8[..., None]).sum(1) / w8.sum(1)[:, None]
    # Everything between the atlas's islands takes the nearest island's colour: the atlas is thousands of small
    # islands, and a viewer that filters the texture would otherwise pull stray colour in at every edge.
    tex = np.zeros((T, T, 3))
    tex[covered] = paint
    idx = ndi.distance_transform_edt(~covered, return_distances=False, return_indices=True)
    tex[~covered] = tex[idx[0][~covered], idx[1][~covered]]
    share = float(painted.mean())
    mesh.visual.material.baseColorTexture = Image.fromarray(np.clip(tex, 0, 255).astype(np.uint8))
    mesh.export(glb_path)
    return dict({k: round(fit[2], 2) for k, fit in fits.items()}, painted=round(share, 2))
