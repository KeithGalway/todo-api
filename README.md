# Organise Todo API

A small REST API that stores the Personal Organiser todo list in the MongoDB database `Todo`, collection `todos`.

## Run locally

1. Install Node.js 20 or newer.
2. Run `npm install`.
3. Set `MONGODB_URI` to a MongoDB connection string.
4. Create a Clerk application and set `CLERK_PUBLISHABLE_KEY` and `CLERK_SECRET_KEY`.
5. Sign in to the app once, then set `TODO_OWNER_USER_ID` to your Clerk user ID. Only this account can access the todo list.
6. Set `CLIENT_ORIGIN` to the frontend origin (comma-separated if there is more than one).
7. Run `npm start`; the API listens on port `10000` by default.

## Endpoints

- `GET /health` reports service and MongoDB connection status.
- `GET /api/todos` returns `{ "todos": [...] }`.
- `POST /api/todos` creates a task. JSON fields: `title` (required), `priority` (`low`, `normal`, or `high`), `dueDate` (`YYYY-MM-DD` or `null`), and `completed`.
- `PATCH /api/todos/:id` updates one or more task fields.
- `DELETE /api/todos/:id` removes a task.

All `/api/todos` routes require a valid Clerk session, and only the user configured by `TODO_OWNER_USER_ID` can access the shared list. Tasks include MongoDB `_id`, `createdAt`, and `updatedAt` fields. The API validates user-provided fields and only allows the configured client origins.

## Sign-in

Configure Google sign-in, passkeys, and email sign-in in the Clerk Dashboard. The Organise app uses Clerk's hosted sign-in UI, which supports mobile browsers and passkeys such as Face ID on compatible iPhones. CORS is an additional browser restriction, not a replacement for authentication.

## Deploy to Render

Create a Render Web Service from this repository and use the included `render.yaml` Blueprint settings. Set `MONGODB_URI`, `CLERK_PUBLISHABLE_KEY`, `CLERK_SECRET_KEY`, `TODO_OWNER_USER_ID`, and `CLIENT_ORIGIN` in Render. For `CLIENT_ORIGIN`, use the exact deployed frontend origin (scheme and hostname, without a trailing slash). Set the API's Render URL as `REACT_APP_TODO_API_URL` and the Clerk publishable key as `REACT_APP_CLERK_PUBLISHABLE_KEY` in the Organise frontend build environment, then rebuild the app. No shared API token is needed.

## Deploy to the VPS

The GitHub Actions workflow tests and deploys pushes to `vps-deployment`.
Configure repository secrets `VPS_TODO_DEPLOY_KEY` and `VPS_KNOWN_HOSTS`, and
repository variable `VPS_HOST`. Manual dispatch requires the workflow to be
present on the default branch. The dedicated SSH key must force the root-owned
`/usr/local/sbin/organise-deploy-todo todo` through a matching sudoers rule,
with terminal allocation and forwarding disabled. The account must not be able
to modify its authorized keys, helper, or sudoers rule.

Install `ops/deploy-todo.py` as the root-owned helper. It also uses the
root-owned client helper `/usr/local/sbin/organise-deploy` for archive
validation. The helper also supports the separately authorized `recipe`,
`onenote`, `importer`, and `finance` services; each SSH key must force its
own fixed service argument. It builds a
candidate image, saves the currently running image as
`organise-todo-api:previous`, and recreates only `todo-api` without its
dependencies. After checking `/health` and the database connection, it records
the workflow run number under `/var/lib/organise-deploy`; older runs are
rejected. If deployment or the health check fails, it attempts to restore the
previous image and checks its health. A failure during rollback needs manual
intervention. Recreating the service briefly interrupts Todo requests; the
database and other services are not restarted.

The `previous` tag is managed by this deployment and is replaced on each new
deployment. Anyone able to push to the deployment branch or use its key can
deploy application code, which runs with the Todo service's credentials.
Protect the branch and key accordingly.

Run the mocked deployment tests on the VPS with
`sudo python3 -B ops/test_deploy_todo.py`. A real deployment still requires a
successful Actions run and an end-to-end check.
