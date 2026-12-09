-- Matches whose camera does not allow set lines (e.g. low, behind the baseline): create_clip set_lines leaves
-- their attacks out and says why. Normal clips and stats are not affected.
alter table video add column set_lines_off text;
