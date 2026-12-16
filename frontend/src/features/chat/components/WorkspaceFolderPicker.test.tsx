// =============================================================================
// WorkspaceFolderPicker tests (Issue #720)
// =============================================================================
// Directory browsing over the hub's folder endpoint: entries, hidden folders,
// breadcrumb navigation, symlink refusal, failure hints and selection.  All
// network calls are mocked.
// =============================================================================

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceFolderPicker } from "./WorkspaceFolderPicker";
import type { WorkspaceFolderListing } from "../../../services/workspaces";

const mocks = vi.hoisted(() => ({
  listWorkspaceFolders: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => mocks);

function listing(
  overrides: Partial<WorkspaceFolderListing> = {},
): WorkspaceFolderListing {
  return {
    ok: true,
    code: null,
    message: "",
    connection_id: "conn-1",
    root_path: "/srv/app",
    path: "",
    absolute_path: "/srv/app",
    parent: null,
    is_repo: false,
    file_count: 2,
    truncated: false,
    entries: [
      {
        name: "projects",
        path: "projects",
        hidden: false,
        is_symlink: false,
        selectable: true,
      },
      {
        name: ".config",
        path: ".config",
        hidden: true,
        is_symlink: false,
        selectable: true,
      },
      {
        name: "linked",
        path: "linked",
        hidden: false,
        is_symlink: true,
        selectable: false,
      },
    ],
    ...overrides,
  };
}

function renderPicker(
  props: Partial<Parameters<typeof WorkspaceFolderPicker>[0]> = {},
) {
  return render(
    <MemoryRouter>
      <WorkspaceFolderPicker
        open
        connectionId="conn-1"
        connectionName="Dev box"
        onClose={vi.fn()}
        onSelect={vi.fn()}
        {...props}
      />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mocks.listWorkspaceFolders.mockReset();
});

describe("WorkspaceFolderPicker", () => {
  it("lists entries, hides dot-folders and reveals them on request", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaceFolders.mockReset();
    mocks.listWorkspaceFolders.mockResolvedValue(listing());

    renderPicker();

    expect(await screen.findByText("projects")).toBeInTheDocument();
    expect(screen.queryByText(".config")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("Show hidden folders"));
    expect(await screen.findByText(".config")).toBeInTheDocument();
  });

  it("navigates through breadcrumbs using the relative prefix", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaceFolders
      .mockResolvedValueOnce(listing())
      .mockResolvedValueOnce(
        listing({
          path: "projects",
          absolute_path: "/srv/app/projects",
          parent: "",
          entries: [
            {
              name: "repo",
              path: "projects/repo",
              hidden: false,
              is_symlink: false,
              selectable: true,
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        listing({
          path: "projects/repo",
          absolute_path: "/srv/app/projects/repo",
          parent: "projects",
          entries: [],
        }),
      );

    renderPicker();

    await user.click(await screen.findByText("projects"));
    expect(await screen.findByText("repo")).toBeInTheDocument();
    expect(mocks.listWorkspaceFolders).toHaveBeenLastCalledWith(
      "conn-1",
      "projects",
      false,
    );

    await user.click(screen.getByText("repo"));
    await waitFor(() =>
      expect(screen.getByText("/srv/app/projects/repo")).toBeInTheDocument(),
    );
    expect(mocks.listWorkspaceFolders).toHaveBeenLastCalledWith(
      "conn-1",
      "projects/repo",
      false,
    );
  });

  it("disables symlink rows and never selects them", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaceFolders.mockResolvedValue(listing());
    const onSelect = vi.fn();

    renderPicker({ onSelect });

    const symlinkButton = await screen.findByRole("button", {
      name: "linked",
    });
    expect(symlinkButton).toBeDisabled();
    await user.click(symlinkButton);
    // The path did not move, so the selection is still the connection root.
    expect(mocks.listWorkspaceFolders).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Select this folder" }));
    expect(onSelect).toHaveBeenCalledWith(null);
  });

  it("renders the unpinned-host-key hint with a settings link", async () => {
    mocks.listWorkspaceFolders.mockResolvedValue(
      listing({
        ok: false,
        code: "host_key_unpinned",
        message: "Pin the host key with a connection test before browsing.",
        entries: [],
      }),
    );

    renderPicker();

    expect(
      await screen.findByText(/Pin the host key with a connection test/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open workspace settings" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Select this folder" }),
    ).toBeDisabled();
  });

  it("reports the truncated note and selects a relative folder", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaceFolders
      .mockResolvedValueOnce(listing({ truncated: true }))
      .mockResolvedValueOnce(
        listing({
          path: "projects",
          absolute_path: "/srv/app/projects",
          parent: "",
          entries: [],
        }),
      );
    const onSelect = vi.fn();

    renderPicker({ onSelect });

    expect(
      await screen.findByText(/Showing the first part of this folder/),
    ).toBeInTheDocument();

    await user.click(screen.getByText("projects"));
    await waitFor(() =>
      expect(screen.getByText("/srv/app/projects")).toBeInTheDocument(),
    );

    await user.click(screen.getByRole("button", { name: "Select this folder" }));
    expect(onSelect).toHaveBeenCalledWith("projects");
  });

  it("selects the connection root explicitly", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaceFolders.mockResolvedValue(
      listing({
        path: "projects",
        absolute_path: "/srv/app/projects",
        parent: "",
        entries: [],
      }),
    );
    const onSelect = vi.fn();

    renderPicker({ initialPath: "projects", onSelect });

    await waitFor(() =>
      expect(mocks.listWorkspaceFolders).toHaveBeenCalledWith(
        "conn-1",
        "projects",
        false,
      ),
    );

    await user.click(screen.getByRole("button", { name: "Use connection root" }));
    expect(onSelect).toHaveBeenCalledWith(null);
  });
});
