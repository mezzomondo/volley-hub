-- Set lines (create_clip set_lines): what the worker measured per attack, and the net position per video.
alter table clip add column analysis jsonb;
-- {"left": x of the left post, "right": x of the right post, "net_y": y of the net top} in the 1280x720 frame
alter table video add column calibration jsonb;
