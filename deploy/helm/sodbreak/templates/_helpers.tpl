{{/*
Shared template blocks. Every Deployment in this chart reads `containerCommon` and
`podCommon`, so a change to the environment wiring or the security context lands in one
place rather than in four.
*/}}

{{- define "sodbreak.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "sodbreak.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "sodbreak.labels" -}}
app.kubernetes.io/name: {{ include "sodbreak.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "sodbreak.selectorLabels" -}}
app.kubernetes.io/name: {{ include "sodbreak.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "sodbreak.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "sodbreak.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "sodbreak.secretName" -}}
{{- default (printf "%s-env" (include "sodbreak.fullname" .)) .Values.secrets.existingSecret -}}
{{- end -}}

{{/*
repository@digest when image.digest is set, so a deployment pins the exact build. Otherwise
repository:tag, and an unset tag falls back to the chart's appVersion.
*/}}
{{- define "sodbreak.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{/*
The worker runs a different image from the web process. docker/Dockerfile builds `worker`
as its own stage: it runs as root and it carries the docker CLI, because the Act stage
starts a sandbox container through the daemon socket. The web stage carries neither.

An empty worker.image.repository means "reuse the web repository", which is what a single
image deployment wants.
*/}}
{{- define "sodbreak.workerImage" -}}
{{- $repo := .Values.worker.image.repository | default .Values.image.repository -}}
{{- $digest := .Values.worker.image.digest | default .Values.image.digest -}}
{{- if $digest -}}
{{ $repo }}@{{ $digest }}
{{- else -}}
{{ $repo }}:{{ .Values.worker.image.tag | default .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{/*
Container fields every sodbreak process shares. The ConfigMap and the Secret arrive through
envFrom rather than through a list of `env` entries, because the settings loader reads the
whole SODBREAK_ namespace and a list would have to repeat every name.

This block holds no `securityContext` and no `volumeMounts`. The worker overrides both, and
a key emitted here and again in that container is a duplicate YAML key rather than an
override. Each container therefore states both itself, and `sodbreak.tmpMount` below is the
one mount they share.
*/}}
{{- define "sodbreak.containerCommon" -}}
imagePullPolicy: {{ .Values.image.pullPolicy }}
envFrom:
  - configMapRef:
      name: {{ include "sodbreak.fullname" . }}
  - secretRef:
      name: {{ include "sodbreak.secretName" . }}
{{- end -}}

{{/*
/tmp as an emptyDir. Every container needs it, because containerSecurityContext sets
readOnlyRootFilesystem and Python writes there.
*/}}
{{- define "sodbreak.tmpMount" -}}
- name: tmp
  mountPath: /tmp
{{- end -}}

{{- define "sodbreak.podCommon" -}}
serviceAccountName: {{ include "sodbreak.serviceAccountName" . }}
securityContext:
  {{- toYaml .Values.podSecurityContext | nindent 2 }}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
The storage init container, shared by both Deployments.

compose.yaml runs this as a service and gates web and worker on
`condition: service_completed_successfully`. Kubernetes has no depends_on, so it runs as an
initContainer instead. `sodbreak storage init` creates nothing that already exists, so two
pods running it concurrently is safe, and so is a pod rescheduled a week after install. A
Helm hook Job would cover the install and not the reschedule.

The retry loop replaces a health check. Neither store image carries a predictable probe
binary, so the loop asks the real question: can sodbreak reach both stores?

`timeout` bounds each attempt. Without it one attempt can hang for the whole boto3 retry
schedule, the loop never reaches its second pass, and the pod sits in Init with no visible
retry count.
*/}}
{{- define "sodbreak.storageInit" -}}
- name: storage-init
  image: {{ include "sodbreak.image" . }}
  {{- include "sodbreak.containerCommon" . | nindent 2 }}
  securityContext:
    {{- toYaml .Values.containerSecurityContext | nindent 4 }}
  volumeMounts:
    {{- include "sodbreak.tmpMount" . | nindent 4 }}
  command:
    - sh
    - -c
    - |
      for attempt in $(seq 1 {{ .Values.storageInit.attempts }}); do
        if timeout {{ .Values.storageInit.timeoutSeconds }} sodbreak storage init --text-logs; then
          echo "storage ready after attempt $attempt"
          exit 0
        fi
        echo "waiting for the stores, attempt $attempt"
        sleep 2
      done
      echo "the stores never answered" >&2
      exit 1
  resources:
    {{- toYaml .Values.storageInit.resources | nindent 4 }}
{{- end -}}
