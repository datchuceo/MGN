#!/bin/bash

set -euo pipefail

# ============================================================
# LOAD AWS CREDENTIALS FROM .ENV FILE
# ============================================================
BASE_DIR="/home/cmuser/SG/MGN/GWH/prod"

ENV_FILE="$BASE_DIR/.env"

if [ ! -f "$ENV_FILE" ]; then
    echo "ERROR: Environment file not found: $ENV_FILE"
    exit 1
fi

set -a
source "$ENV_FILE"
set +a

echo "AWS credentials loaded from .env file"


# ============================================================
# CONFIGURATION
# ============================================================

REGION="us-east-2"

CSV_FILE="$BASE_DIR/tracker.csv"
EC2_CSV="$BASE_DIR/EC2_CSV.csv"
HTML_FILE="$BASE_DIR/index.html"
JOBS_FILE="$BASE_DIR/mgn_jobs.tsv"

BUILD_REPORT="$BASE_DIR/build_report.py"

CONCIERTO_LOGO="$BASE_DIR/concierto.png"
CLIENT_LOGO="$BASE_DIR/greenway.png"

S3_BUCKET="s3://concierto.cloud.mgn/prod/"

AWS_CLI="/usr/local/bin/aws"

# Configure these credentials or replace with IAM roles.
# Do not hardcode actual secrets in this script.
#
# Example:
# export MGN_AWS_ACCESS_KEY_ID="..."
# export MGN_AWS_SECRET_ACCESS_KEY="..."
# export S3_AWS_ACCESS_KEY_ID="..."
# export S3_AWS_SECRET_ACCESS_KEY="..."

: "${MGN_AWS_ACCESS_KEY_ID:?MGN_AWS_ACCESS_KEY_ID is required}"
: "${MGN_AWS_SECRET_ACCESS_KEY:?MGN_AWS_SECRET_ACCESS_KEY is required}"
: "${S3_AWS_ACCESS_KEY_ID:?S3_AWS_ACCESS_KEY_ID is required}"
: "${S3_AWS_SECRET_ACCESS_KEY:?S3_AWS_SECRET_ACCESS_KEY is required}"

mkdir -p "$BASE_DIR"

# ============================================================
# TEMPORARY FILES
# ============================================================

TEMP_DIR=$(mktemp -d)

trap 'rm -rf "$TEMP_DIR"' EXIT

MGN_JSON="$TEMP_DIR/mgn.json"
JOBS_JSON="$TEMP_DIR/jobs.json"
EC2_JSON="$TEMP_DIR/ec2.json"
VOL_JSON="$TEMP_DIR/volumes.json"

# ============================================================
# FUNCTIONS
# ============================================================

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

aws_mgn() {
    AWS_ACCESS_KEY_ID="$MGN_AWS_ACCESS_KEY_ID" \
    AWS_SECRET_ACCESS_KEY="$MGN_AWS_SECRET_ACCESS_KEY" \
    "$AWS_CLI" "$@"
}

aws_s3() {
    AWS_ACCESS_KEY_ID="$S3_AWS_ACCESS_KEY_ID" \
    AWS_SECRET_ACCESS_KEY="$S3_AWS_SECRET_ACCESS_KEY" \
    "$AWS_CLI" "$@"
}

START_TIME=$(date +%s)

log "=============================================="
log "Starting MGN Production Dashboard Generation"
log "Region: $REGION"
log "=============================================="

# ============================================================
# STEP 1: FETCH MGN JOBS
# ============================================================

log "Fetching MGN Jobs..."

aws_mgn mgn describe-jobs \
    --region "$REGION" \
    --output json \
    > "$JOBS_JSON"

# Build SourceServerID -> EC2 Instance ID mapping.
# Keep the latest job record with a launched instance.

jq -r '
    [
      .items[]?
      | . as $job
      | .participatingServers[]?
      | select(.launchedEc2InstanceID != null)
      | {
          sid: .sourceServerID,
          instance: .launchedEc2InstanceID,
          timestamp: ($job.endedDateTime //
                      $job.creationDateTime // "")
        }
    ]
    | sort_by(.timestamp)
    | group_by(.sid)
    | .[]
    | last
    | [.sid, .instance]
    | @tsv
' "$JOBS_JSON" > "$JOBS_FILE"

log "MGN Job mapping generated."

# ============================================================
# STEP 2: FETCH MGN SOURCE SERVERS
# ============================================================

log "Fetching MGN Source Servers..."

# AWS CLI automatically handles pagination.

aws_mgn mgn describe-source-servers \
    --region "$REGION" \
    --output json \
    > "$MGN_JSON"

# ============================================================
# STEP 3: GENERATE MGN CSV
# ============================================================

log "Generating MGN inventory CSV..."

jq -r \
    --rawfile jobs "$JOBS_FILE" '

    (
      $jobs
      | split("\n")
      | map(select(length > 0) | split("\t"))
      | map(select(length >= 2) | {
          key: .[0],
          value: .[1]
        })
      | from_entries
    ) as $jobmap

    |

    (
      [
        "SERVER",
        "OS",
        "SOURCE_IP",
        "SOURCE_SERVER_ID",
        "REPLICATION_START",
        "SYNC_PERCENT",
        "REPLICATION",
        "LIFECYCLE",
        "ARCHIVED",
        "TEST_INSTANCE_ID"
      ] | @csv
    ),

    (
      .items[]?

      |

      (
        [.dataReplicationInfo.replicatedDisks[]?
          | (.replicatedStorageBytes // 0)]
        | add // 0
      ) as $rep

      |

      (
        [.dataReplicationInfo.replicatedDisks[]?
          | (.totalStorageBytes // 0)]
        | add // 0
      ) as $tot

      |

      .sourceServerID as $sid

      |

      [
        (
          .tags.Name //
          .sourceProperties.identificationHints.hostname //
          "N/A"
        ),

        (
          .sourceProperties.os.fullString //
          "Unknown"
        ),

        (
          .sourceProperties.networkInterfaces[0].ips[0] //
          "N/A"
        ),

        ($sid // ""),

        (
          .lifeCycle.addedToServiceDateTime //
          "N/A"
        ),

        (
          if $tot > 0 then
            ((($rep / $tot) * 100) | floor | tostring) + "%"
          else
            "0%"
          end
        ),

        (
          .dataReplicationInfo.dataReplicationState //
          "N/A"
        ),

        (
          .lifeCycle.state //
          "N/A"
        ),

        (.isArchived // false | tostring),

        ($jobmap[$sid] // "")
      ]

      | @csv
    )

' "$MGN_JSON" > "$CSV_FILE"

log "MGN CSV generated: $CSV_FILE"

# ============================================================
# STEP 4: FETCH EC2 INSTANCES
# ============================================================

log "Fetching EC2 Instances..."

aws_mgn ec2 describe-instances \
    --region "$REGION" \
    --output json \
    > "$EC2_JSON"

log "EC2 instance data downloaded."

# ============================================================
# STEP 5: FETCH ALL EBS VOLUMES
# ============================================================

log "Fetching EBS Volume Information..."

aws_mgn ec2 describe-volumes \
    --region "$REGION" \
    --output json \
    > "$VOL_JSON"

log "EBS volume data downloaded."

# ============================================================
# STEP 6: GENERATE OPTIMIZED EC2 INVENTORY
# ============================================================

log "Generating optimized EC2 inventory..."

jq -r \
    --slurpfile volumes "$VOL_JSON" '

    (
      $volumes[0].Volumes
      | map({
          key: .VolumeId,
          value: .Size
        })
      | from_entries
    ) as $volume_sizes

    |

    (
      [
        "NAME",
        "INSTANCE_ID",
        "AMI_ID",
        "INSTANCE_TYPE",
        "OS_TYPE",
        "ARCHITECTURE",
        "VPC_ID",
        "SUBNET_ID",
        "SECURITY_GROUP_IDS",
        "PRIVATE_IP",
        "STATE",
        "AVAILABILITY_ZONE",
        "ROOT_VOLUME_GB",
        "TOTAL_EBS_GB",
        "LAUNCH_TIME_IST"
      ] | @csv
    ),

    (
      .Reservations[].Instances[]

      |

      . as $instance

      |

      (
        [.Tags[]?
          | select(.Key == "Name")
          | .Value]
        | first // "N/A"
      ) as $name

      |

      select(
        (
          $name
          | ascii_downcase
          | contains("aws application migration service")
        ) | not
      )

      |

      (
        [
          .BlockDeviceMappings[]?
          | select(.DeviceName == $instance.RootDeviceName)
          | .Ebs.VolumeId
        ]
        | first // ""
      ) as $root_volume

      |

      (
        $volume_sizes[$root_volume] // 0
      ) as $root_size

      |

      (
        [
          .BlockDeviceMappings[]?
          | $volume_sizes[.Ebs.VolumeId] // 0
        ]
        | add // 0
      ) as $total_size

      |

      [
        $name,
        .InstanceId,
        .ImageId,
        .InstanceType,
        .PlatformDetails,
        .Architecture,
        .VpcId,
        .SubnetId,
        (
          [.SecurityGroups[]?.GroupId]
          | join(";")
        ),
        .PrivateIpAddress,
        .State.Name,
        .Placement.AvailabilityZone,
        $root_size,
        $total_size,
        .LaunchTime
      ]

      | @tsv
    )

' "$EC2_JSON" |

{
    echo "NAME,INSTANCE_ID,AMI_ID,INSTANCE_TYPE,OS_TYPE,ARCHITECTURE,VPC_ID,SUBNET_ID,SECURITY_GROUP_IDS,PRIVATE_IP,STATE,AVAILABILITY_ZONE,ROOT_VOLUME_GB,TOTAL_EBS_GB,LAUNCH_TIME_IST"

    while IFS=$'\t' read -r \
        NAME INSTANCE_ID AMI_ID INSTANCE_TYPE OS_TYPE \
        ARCH VPC_ID SUBNET_ID SG_IDS PRIVATE_IP \
        STATE AZ ROOT_SIZE TOTAL_SIZE LAUNCH_TIME

    do

        IST_TIME=$(TZ=Asia/Kolkata \
            date -d "$LAUNCH_TIME" \
            "+%Y-%m-%d %H:%M:%S IST")

        # Generate properly escaped CSV fields
        jq -nr \
            --arg name "$NAME" \
            --arg id "$INSTANCE_ID" \
            --arg ami "$AMI_ID" \
            --arg type "$INSTANCE_TYPE" \
            --arg os "$OS_TYPE" \
            --arg arch "$ARCH" \
            --arg vpc "$VPC_ID" \
            --arg subnet "$SUBNET_ID" \
            --arg sg "$SG_IDS" \
            --arg ip "$PRIVATE_IP" \
            --arg state "$STATE" \
            --arg az "$AZ" \
            --arg root "$ROOT_SIZE" \
            --arg total "$TOTAL_SIZE" \
            --arg launch "$IST_TIME" \
            '[
              $name,
              $id,
              $ami,
              $type,
              $os,
              $arch,
              $vpc,
              $subnet,
              $sg,
              $ip,
              $state,
              $az,
              $root,
              $total,
              $launch
            ] | @csv'

    done

} > "$EC2_CSV"

log "EC2 inventory generated: $EC2_CSV"

# ============================================================
# STEP 7: STATISTICS
# ============================================================

log "Calculating MGN statistics..."

TOTAL_SERVERS=$(
    jq '.items | length' "$MGN_JSON"
)

ARCHIVED_SERVERS=$(
    jq '[.items[]? | select(.isArchived == true)] | length' "$MGN_JSON"
)

ACTIVE_SERVERS=$((TOTAL_SERVERS - ARCHIVED_SERVERS))

EC2_COUNT=$(
    tail -n +2 "$EC2_CSV" | wc -l
)

log "=============================================="
log "MGN STATISTICS"
log "=============================================="

log "Total MGN Servers    : $TOTAL_SERVERS"
log "Active MGN Servers   : $ACTIVE_SERVERS"
log "Archived MGN Servers : $ARCHIVED_SERVERS"
log "EC2 Instances        : $EC2_COUNT"

# ============================================================
# STEP 8: GENERATE HTML DASHBOARD
# ============================================================

log "Generating HTML Dashboard..."

python3 "$BUILD_REPORT" \
    "$CSV_FILE" \
    "$CONCIERTO_LOGO" \
    "$CLIENT_LOGO" \
    "$HTML_FILE" \
    --ec2 "$EC2_CSV"

log "HTML dashboard generated: $HTML_FILE"

# ============================================================
# STEP 9: UPLOAD TO S3
# ============================================================

log "Uploading HTML dashboard to S3..."

aws_s3 s3 cp \
    "$HTML_FILE" \
    "$S3_BUCKET"

log "S3 upload completed."

# ============================================================
# STEP 10: EXECUTION SUMMARY
# ============================================================

END_TIME=$(date +%s)

DURATION=$((END_TIME - START_TIME))

log "=============================================="
log "REPORT GENERATION COMPLETED"
log "=============================================="

log "MGN CSV  : $CSV_FILE"
log "EC2 CSV  : $EC2_CSV"
log "HTML     : $HTML_FILE"
log "S3       : $S3_BUCKET"

log "Execution Time: ${DURATION} seconds"

log "=============================================="