# The odata image, unchanged, plus what AWS Lambda needs to run it and the test's routes.
# Built by lambda_test.py. Test only: nothing deploys this.
ARG ODATA_IMAGE
FROM ${ODATA_IMAGE}
# Turns Lambda's calls into ordinary HTTP requests to the server on $PORT.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter
COPY scripts/lambda_test/service.py ./lambda_test_service.py
# Lambda runs the container as a user of its own, on a read-only disk.
USER root
RUN chmod -R a+rX /home/norris
USER norris
ENV AWS_LWA_READINESS_CHECK_PATH=/health/live \
    AWS_LWA_INVOKE_MODE=response_stream \
    AWS_LWA_ASYNC_INIT=true \
    HEALTH_DEPENDENCY_CHECKS=false \
    PYTHONDONTWRITEBYTECODE=1
CMD ["uvicorn", "lambda_test_service:service", "--host", "0.0.0.0", "--port", "8080"]
