# -*- coding: utf-8 -*-
'''
Collection targets: the accepted forms and their canonical form. Used by
the command line (cli.targets) and the library interface.
'''

# import modules
import re


# accepted target forms
USERNAME_OR_ID = re.compile(r'^(?:[A-Za-z0-9_]+|-?[0-9]+)$')
PUBLIC_LINK = re.compile(
	r'^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?'
	r'([A-Za-z0-9_]+)/?$',
	re.IGNORECASE
)
TARGET_FORMS = 'use a username, @username, t.me/username, or a numeric id'


def normalize_target(text):
	'''
	One target in canonical form: a bare username or numeric id. `@name`
	and public t.me/name links become `name`. Returns None for a blank
	value; raises ValueError for anything else (paths, invite links,
	post links).
	'''
	value = text.strip()
	if not value:
		return None

	if value.startswith('@'):
		value = value[1:]
	else:
		link = PUBLIC_LINK.match(value)
		if link:
			value = link.group(1)

	if not USERNAME_OR_ID.match(value):
		raise ValueError(f'unsupported target {text.strip()!r}')
	return value
