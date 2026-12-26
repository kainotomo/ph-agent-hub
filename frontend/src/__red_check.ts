// Deliberate type error used to prove the PR Frontend gate turns a pull
// request red without anyone dispatching a workflow by hand (Issue #802).
// The scratch branch and its pull request are closed again immediately.
export const redCheck: number = "definitely not a number";
