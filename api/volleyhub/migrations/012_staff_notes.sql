-- Staff notes also cover a whole team (person_id null), with an optional area (setting, reception, rotations...).
-- Notes loaded from the coach's files carry created_by = 'import' and are replaced on each import.
alter table staff_note alter column person_id drop not null;
alter table staff_note add column area text;
alter table staff_note add constraint staff_note_subject check (person_id is not null or team_id is not null);
create index staff_note_team on staff_note (team_id, noted_on);
