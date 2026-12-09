const expected = `v${require('./package.json').version}`;
const actual = process.env.RELEASE_TAG;

if (actual !== expected) {
  console.error(`Release tag ${actual} does not match desktop version ${expected}.`);
  process.exitCode = 1;
} else {
  console.log(`Release tag ${actual} matches the desktop version.`);
}
