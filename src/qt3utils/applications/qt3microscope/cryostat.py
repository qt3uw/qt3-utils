"""
Cryostat clearance for the TQLM XY micrometers.

The cryostat lid has a recess: a straight-walled bore (the lip), then a cone
narrowing down to the window over the sample. The objective dips into it, so
how far the stage may move off the cone's axis depends on how deep the
objective's tip is, which the user reads off the manual Z micrometer.

All lengths here are in mm except stage positions (µm). Profile section
(TQLM.yaml, microstage: cryostat:):

    cryostat:
      center_um: [3679.7, 9730.5]   # stage X, Y with the objective centered over the cone
      z_top: 3.2                    # Z micrometer reading with the tip level with the top
      z_down: decreases             # the reading decreases as the objective is lowered
      margin_mm: 0.5                # kept clear of the wall
      bore: {top_diameter: 35.44, bottom_diameter: 25.26, lip: 1.21, depth: 4.12}
      # Objective outline from the tip up: [height above the tip, diameter],
      # straight lines between the points, the last diameter from there up.
      objective: [[0, 17.7], [0.05, 17.7], [0.05, 25], [1.85, 29.5]]

Tip depth below the top = z_top - reading. A reading of 0 or less means the
micrometer can't show how deep the tip is, so the deepest case (the floor) is
assumed. The stage moves X first, then Y, so a move between two points inside
the circle can cut a corner outside it; path() picks a safe order or breaks
the move into small steps.
"""

import math


class Cryostat:
    def __init__(self, cfg):
        cfg = dict(cfg or {})
        cx, cy = cfg.get("center_um", (0.0, 0.0))
        self.center = (float(cx), float(cy))
        self.z_top = float(cfg.get("z_top", 0.0))
        self.z_sign = -1.0 if str(cfg.get("z_down", "decreases")).lower().startswith("dec") else 1.0
        self.margin = float(cfg.get("margin_mm", 0.5))
        bore = dict(cfg.get("bore") or {})
        self.r_top = float(bore.get("top_diameter", 35.44)) / 2
        self.r_bottom = float(bore.get("bottom_diameter", 25.26)) / 2
        self.lip = float(bore.get("lip", 1.21))
        self.depth = float(bore.get("depth", 4.12))
        prof = cfg.get("objective") or [[0, 29.5]]
        self.objective = [(float(h), float(d) / 2) for h, d in prof]  # in order, from the tip up
        self.step_um = float(cfg.get("path_step_um", 50.0))

    # ----- geometry (mm) -----
    def tip_depth(self, reading):
        """Tip depth below the cryostat top for a Z micrometer reading.
        At or past the end of the scale (reading <= 0 when it counts down),
        the tip could be anywhere down to the floor, so assume the floor."""
        reading = float(reading)
        if self.z_sign < 0 and reading <= 0:
            return self.depth
        return max(0.0, (self.z_top - reading) * (-self.z_sign))

    def bore_radius(self, d):
        """Radius of the recess at depth d below the top."""
        if d <= self.lip:
            return self.r_top
        if d > self.depth + 1e-9:
            return -math.inf  # below the floor: there is no room at all
        k = (self.r_top - self.r_bottom) / (self.depth - self.lip)
        return self.r_top - k * (d - self.lip)

    def reach_mm(self, tip_depth):
        """How far (mm) the objective's axis can be from the cone axis at this
        tip depth before it touches, with no margin. None: no limit (above the top)."""
        if tip_depth <= 0:
            return None
        # Both outlines are straight between their corners, so the tightest
        # spot is at a corner of one of them: check the objective's corners
        # and the heights where the lip and the floor meet the objective.
        heights = {h for h, _ in self.objective}
        heights |= {tip_depth, tip_depth - self.lip, tip_depth - self.depth, 0.0}
        reach = math.inf
        for h in heights:
            if 0 <= h <= tip_depth:  # this part of the objective is at or below the top surface
                for r in self._obj_radii(h):
                    reach = min(reach, self.bore_radius(tip_depth - h) - r)
        return reach

    def _obj_radii(self, h):
        """Objective radius at height h above the tip (both values at a step)."""
        pts = self.objective
        if h <= pts[0][0]:
            return [pts[0][1]]
        out = []
        for (h0, r0), (h1, r1) in zip(pts, pts[1:]):
            if h0 <= h <= h1:
                out.append(r0 if h1 == h0 else r0 + (r1 - r0) * (h - h0) / (h1 - h0))
                if h1 == h0:
                    out.append(r1)
        return out or [pts[-1][1]]

    def radius_um(self, reading):
        """Allowed radius (µm) around the center for a Z reading. None: no
        limit. 0 or less: no XY moves allowed at this depth."""
        reach = self.reach_mm(self.tip_depth(reading))
        if reach is None:
            return None
        return (reach - self.margin) * 1000.0

    def max_safe_depth(self):
        """Deepest tip depth (mm) that still leaves room to move, for the notes."""
        lo, hi = 0.0, self.depth
        for _ in range(60):
            mid = (lo + hi) / 2
            if (self.reach_mm(mid) or 0) - self.margin > 0:
                lo = mid
            else:
                hi = mid
        return lo

    # ----- stage positions (µm) -----
    def inside(self, x, y, radius_um):
        if radius_um is None:
            return True
        return math.hypot(x - self.center[0], y - self.center[1]) <= radius_um + 1e-6

    def path(self, start, end, radius_um):
        """Waypoints to reach end from start, each reached by one move_to (X
        then Y), never leaving the circle. None if there is no safe path."""
        (x0, y0), (x1, y1) = start, end
        if radius_um is None:
            return [end]
        if not (self.inside(x0, y0, radius_um) and self.inside(x1, y1, radius_um)):
            return None
        if self.inside(x1, y0, radius_um):  # X first, then Y: the normal order
            return [end]
        if self.inside(x0, y1, radius_um):  # Y first, then X
            return [(x0, y1), end]
        # Small steps along the straight line (inside, since a circle is convex);
        # each step's corner is checked too.
        n = max(1, math.ceil(max(abs(x1 - x0), abs(y1 - y0)) / self.step_um))
        pts, px, py = [], x0, y0
        for i in range(1, n + 1):
            qx, qy = x0 + (x1 - x0) * i / n, y0 + (y1 - y0) * i / n
            if self.inside(qx, py, radius_um):
                pts.append((qx, qy))
            elif self.inside(px, qy, radius_um):
                pts += [(px, qy), (qx, qy)]
            else:
                return None
            px, py = qx, qy
        return pts
