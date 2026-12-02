// Props for any box where someone types a code (room codes, task list codes).
// Phones otherwise "fix" codes that look like words: iOS autocorrect turns WHTA into WHAT,
// keyboards suggest words or SMS codes, and spell check underlines them.
// autoCorrect is not a standard React prop, but React passes it through to the HTML attribute
// that iOS Safari (and newer Chrome) read.
export const CODE_INPUT_PROPS = Object.freeze({
    type: 'text',
    autoComplete: 'off',
    autoCorrect: 'off',
    autoCapitalize: 'characters',
    spellCheck: false,
    inputMode: 'text',
    enterKeyHint: 'go',
    'data-lpignore': 'true',
    translate: 'no',
});
