% load_live.m -- read the live (wireless, 125 Hz) EEG of one Run (MATLAB or GNU Octave, no toolbox).
% The live CSV is already in microvolts: columns lsl_timestamp, CH1..CH16.
% The file is found through manifest.csv (columns used: run_id, role, path).
% Usage:  eeg = load_live('manifest.csv', 'run_001', '/path/to/data');
% Returns a struct: eeg.labels (1x17 column names), eeg.data (samples x 17, double; an empty cell
% is NaN, never 0), eeg.sfreq (125), eeg.file (the CSV read).  Uses only fgetl/textscan/strcmp,
% which MATLAB and Octave both have (Octave has no readtable).
function eeg = load_live(manifest_csv, run_id, data_root)
  man = read_manifest(manifest_csv);
  hit = find(strcmp(man.run_id, run_id) & strcmp(man.role, 'live_csv'), 1);
  if isempty(hit)
    error('no live_csv for %s', run_id);
  end
  file = fullfile(data_root, man.path{hit});
  fid = fopen(file, 'r');
  if fid < 0
    error('cannot open %s', file);
  end
  header = strip_cr(fgetl(fid));
  labels = split_csv_line(header);
  fmt = repmat('%f', 1, numel(labels));
  cells = textscan(fid, fmt, 'Delimiter', ',', 'EmptyValue', NaN, 'CollectOutput', true);
  complete = feof(fid);
  fclose(fid);
  data = cells{1};
  if ~complete
    error('could not parse %s after data row %d', file, size(data, 1));
  end
  eeg = struct('labels', {labels}, 'data', data, 'sfreq', 125, 'file', file);
end

function man = read_manifest(manifest_csv)
  fid = fopen(manifest_csv, 'r');
  if fid < 0
    error('cannot open %s', manifest_csv);
  end
  header = split_csv_line(strip_cr(fgetl(fid)));
  rows = {};
  line = fgetl(fid);
  while ischar(line)
    line = strip_cr(line);
    if ~isempty(line)
      rows{end + 1} = split_csv_line(line); %#ok<AGROW>
    end
    line = fgetl(fid);
  end
  fclose(fid);
  names = {'run_id', 'role', 'path'};
  man = struct();
  for k = 1:numel(names)
    col = find(strcmp(header, names{k}), 1);
    if isempty(col)
      error('manifest %s has no %s column', manifest_csv, names{k});
    end
    values = cell(1, numel(rows));
    for r = 1:numel(rows)
      values{r} = rows{r}{col};
    end
    man.(names{k}) = values;
  end
end

function line = strip_cr(line)
  if ischar(line) && ~isempty(line) && line(end) == sprintf('\r')
    line = line(1:end - 1);
  end
end

function fields = split_csv_line(line)
  % One CSV record (RFC 4180): a comma inside double quotes is kept, "" inside quotes is one quote.
  fields = {};
  current = '';
  quoted = false;
  k = 1;
  n = numel(line);
  while k <= n
    c = line(k);
    if quoted
      if c == '"'
        if k < n && line(k + 1) == '"'
          current(end + 1) = '"'; %#ok<AGROW>
          k = k + 1;
        else
          quoted = false;
        end
      else
        current(end + 1) = c; %#ok<AGROW>
      end
    elseif c == '"'
      quoted = true;
    elseif c == ','
      fields{end + 1} = current; %#ok<AGROW>
      current = '';
    else
      current(end + 1) = c; %#ok<AGROW>
    end
    k = k + 1;
  end
  fields{end + 1} = current;
end
