"""
Animation and Physics Engine for Shadow Cursor.
Implements quadratic Bézier swoops, dynamic tangent rotation, and spring damping.
"""

import math
from typing import Tuple, List

class BezierFlight:
    """
    Computes quadratic Bézier trajectories with apex elevation,
    tangent rotation, and scale pulsation.
    """
    def __init__(self, p0: Tuple[float, float], p2: Tuple[float, float], apex_lift: float = 140.0):
        self.p0 = p0 # Start point (x, y)
        self.p2 = p2 # End target point (x, y)
        
        # Calculate intermediate apex control point P1
        # Elevated upwards by apex_lift
        mid_x = (p0[0] + p2[0]) / 2.0
        mid_y = (p0[1] + p2[1]) / 2.0
        
        # Scale lift based on travel distance
        distance = math.hypot(p2[0] - p0[0], p2[1] - p0[1])
        scaled_lift = min(apex_lift, distance * 0.35)
        
        self.p1 = (mid_x, mid_y - scaled_lift)

    def evaluate(self, t: float) -> Tuple[float, float]:
        """
        B(t) = (1-t)^2 * P0 + 2(1-t)t * P1 + t^2 * P2
        """
        t = max(0.0, min(1.0, t))
        inv_t = 1.0 - t
        
        x = (inv_t ** 2) * self.p0[0] + 2 * inv_t * t * self.p1[0] + (t ** 2) * self.p2[0]
        y = (inv_t ** 2) * self.p0[1] + 2 * inv_t * t * self.p1[1] + (t ** 2) * self.p2[1]
        return x, y

    def tangent_angle(self, t: float) -> float:
        """
        Calculates the angle of the trajectory in degrees at parameter t.
        Velocity B'(t) = 2(1-t)(P1 - P0) + 2t(P2 - P1)
        """
        t = max(0.0, min(1.0, t))
        inv_t = 1.0 - t
        
        vx = 2 * inv_t * (self.p1[0] - self.p0[0]) + 2 * t * (self.p2[0] - self.p1[0])
        vy = 2 * inv_t * (self.p1[1] - self.p0[1]) + 2 * t * (self.p2[1] - self.p1[1])
        
        if math.hypot(vx, vy) < 1e-4:
            return 0.0
            
        # Angle in degrees (0 deg pointing right, 90 deg pointing down)
        angle_rad = math.atan2(vy, vx)
        return math.degrees(angle_rad)

    def scale_factor(self, t: float, max_scale: float = 1.35) -> float:
        """
        Apex scaling: peaks at t = 0.5 to give a 3D "swoop" sensation.
        """
        t = max(0.0, min(1.0, t))
        # Parabolic peak: 4 * t * (1 - t) ranges from 0 to 1
        apex = 4.0 * t * (1.0 - t)
        return 1.0 + (max_scale - 1.0) * apex

def ease_in_out_cubic(t: float) -> float:
    """Standard cubic ease-in-out for smooth departure and arrival."""
    if t < 0.5:
        return 4.0 * t * t * t
    else:
        p = 2.0 * t - 2.0
        return 0.5 * p * p * p + 1.0

def spring_follow(current: Tuple[float, float], target: Tuple[float, float], damping: float) -> Tuple[float, float]:
    """
    Interpolates current position toward target using exponential decay / spring damping.
    """
    cx, cy = current
    tx, ty = target
    nx = cx + (tx - cx) * damping
    ny = cy + (ty - cy) * damping
    return nx, ny
