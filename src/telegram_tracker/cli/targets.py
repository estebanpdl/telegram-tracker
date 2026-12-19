# -*- coding: utf-8 -*-
'''
Collection targets from --telegram-channel or --batch-file: normalization
(see telegram_tracker.targets for the accepted forms) and deduplication.
'''

# import local submodules
from telegram_tracker.targets import TARGET_FORMS, normalize_target
from telegram_tracker.utils import cmd_request_type


def read_targets(args, parser):
	'''
	Targets from --telegram-channel, or one per line from --batch-file,
	normalized (see normalize_target) and deduplicated case-insensitively,
	first occurrence kept. Blank lines are skipped. Returns (targets,
	number of targets given). An unreadable batch file or an unsupported
	target is an argument error (exit 2).
	'''
	req_type, req_input = cmd_request_type(args)
	if req_type != 'batch':
		try:
			target = normalize_target(req_input)
		except ValueError as exc:
			parser.error(f'--telegram-channel: {exc}; {TARGET_FORMS}')
		if target is None:
			parser.error('--telegram-channel is empty')
		return [target], 1

	try:
		with open(req_input, encoding='utf-8', mode='r') as reader:
			lines = reader.read().splitlines()
	except (OSError, UnicodeDecodeError) as exc:
		reason = getattr(exc, 'strerror', None) or str(exc)
		parser.error(f'cannot read --batch-file {req_input!r}: {reason}')

	targets, seen, given = [], set(), 0
	for number, line in enumerate(lines, start=1):
		try:
			target = normalize_target(line)
		except ValueError as exc:
			parser.error(f'--batch-file {req_input!r} line {number}: {exc}; {TARGET_FORMS}')
		if target is None:
			continue
		given += 1
		if target.lower() not in seen:
			seen.add(target.lower())
			targets.append(target)
	return targets, given
